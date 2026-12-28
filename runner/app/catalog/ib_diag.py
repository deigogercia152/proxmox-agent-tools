#!/usr/bin/env python3
"""ib-diag: the closed catalog of read-only diagnostics.

This one file is used twice:

- On every target it is installed as /usr/local/sbin/ib-diag and runs as the SSH
  forced command of the `diag` user, through sudo:
      command="/usr/bin/sudo -n /usr/local/sbin/ib-diag",from="<management IP>",restrict ssh-ed25519 ...
  The words the client sent arrive in SSH_ORIGINAL_COMMAND. They are parsed and
  validated here and executed without a shell, so a client can never run anything
  outside this catalog, whatever it sends.
- The runner imports it to validate requests and build those words, so both sides
  share one definition of what is allowed.

Wire format:  [lxc <ctid>] <operation> [key=value ...]
On the Proxmox host, the `lxc <ctid>` prefix runs the operation inside that
container with `pct exec`, which is how LXCs are read without SSH of their own.

Standard library only: it must run on any Debian target with python3.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
import sys
import urllib.parse
from dataclasses import dataclass
from typing import Callable

MAX_OUTPUT = 512 * 1024
MAX_FILE_BYTES = 256 * 1024
TIMEOUT_SECONDS = 30
_ENV = {"PATH": "/usr/local/sbin:/usr/sbin:/usr/bin:/sbin:/bin", "LANG": "C.UTF-8", "PAGER": "cat", "SYSTEMD_PAGER": ""}


class CatalogError(ValueError):
    """The request is not in the catalog or a parameter is invalid."""


# --- parameters ---------------------------------------------------------------


def _pattern(regex: str, label: str) -> Callable[[str], str]:
    compiled = re.compile(regex)

    def check(value: str) -> str:
        if not compiled.fullmatch(value):
            raise CatalogError(f"Invalid {label}: {value!r}")
        return value

    return check


def _int_range(low: int, high: int, label: str) -> Callable[[str], str]:
    def check(value: str) -> str:
        if not value.isdigit() or not low <= int(value) <= high:
            raise CatalogError(f"Invalid {label}: {value!r} (expected {low}-{high})")
        return str(int(value))

    return check


UNIT = _pattern(r"[A-Za-z0-9][A-Za-z0-9@._:-]{0,127}", "systemd unit")
CONTAINER = _pattern(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", "container name")
LINES = _int_range(1, 2000, "lines")
PORT = _int_range(1, 65535, "port")
URL_PATH = _pattern(r"/[A-Za-z0-9._~/?=&%+-]{0,255}", "URL path")
DEVICE = _pattern(r"/dev/(sd[a-z]{1,2}|nvme[0-9]{1,2}n[0-9]{1,2}|hd[a-z])", "disk device")
CTID = _int_range(100, 999_999_999, "container id")
IPV4 = _pattern(r"((25[0-5]|2[0-4][0-9]|1[0-9][0-9]|[1-9]?[0-9])\.){3}(25[0-5]|2[0-4][0-9]|1[0-9][0-9]|[1-9]?[0-9])", "IPv4 address")
HOSTNAME = _pattern(r"(?=.{1,253}$)[A-Za-z0-9]([A-Za-z0-9-]{0,62})(\.[A-Za-z0-9]([A-Za-z0-9-]{0,62}))*\.?", "hostname")
# egress_check: hosts that installs and image pulls need. Changing it needs ib-diag reinstalled on targets.
EGRESS_HOSTS = (
    "deb.debian.org", "security.debian.org", "download.docker.com", "registry-1.docker.io",
    "ghcr.io", "github.com", "pkgs.tailscale.com", "acme-v02.api.letsencrypt.org",
)  # fmt: skip


def _egress_host(value: str) -> str:
    if value not in EGRESS_HOSTS:
        raise CatalogError(f"egress_check only probes: {', '.join(EGRESS_HOSTS)}")
    return value


_FILE_PATH = re.compile(r"/[A-Za-z0-9._@+/-]{1,255}")

# read_file: only these trees, and never anything that looks like a credential.
READ_ROOTS = ("/etc/", "/opt/", "/srv/", "/var/log/", "/home/", "/usr/local/etc/")
_DENY_PARTS = re.compile(
    r"(^|/)(\.env[^/]*|shadow-?|gshadow-?|\.ssh|\.gnupg|\.docker|priv|private|secrets?|"
    r"id_[a-z0-9]+|[^/]*\.(pem|key|p12|pfx|kdbx|keytab|crt))(/|$)",
    re.IGNORECASE,
)
_DENY_WORDS = re.compile(r"key|secret|token|passw|credential|\.env|netrc|pgpass|_history|\.ovpn|\.kube", re.IGNORECASE)
_DENY_PREFIXES = ("/root", "/etc/ssh/ssh_host_", "/etc/pve/priv", "/etc/sudoers", "/etc/ib-")


def check_read_path(path: str) -> str:
    """Raise CatalogError unless `path` may be read. Applied to the requested and the resolved path."""
    if not _FILE_PATH.fullmatch(path) or ".." in path.split("/") or "//" in path:
        raise CatalogError(f"Invalid file path: {path!r}")
    if not path.startswith(READ_ROOTS):
        raise CatalogError(f"read_file only reads under: {', '.join(READ_ROOTS)}")
    name = path.rsplit("/", 1)[-1]
    if path.startswith(_DENY_PREFIXES) or _DENY_PARTS.search(path) or _DENY_WORDS.search(name):
        raise CatalogError(f"read_file refuses paths that may hold secrets: {path!r}")
    return path


READ_PATH = check_read_path

# file_owner / list_dir show owners and modes, never content, so they reach a few more trees.
META_ROOTS = READ_ROOTS + ("/dev/", "/var/lib/", "/mnt/", "/media/", "/run/", "/config/", "/data/")
_META_DENY = re.compile(r"(^|/)(\.ssh|\.gnupg|priv)(/|$)")


def check_meta_path(path: str) -> str:
    """Raise CatalogError unless the owner and mode of `path` may be shown."""
    if not _FILE_PATH.fullmatch(path) or ".." in path.split("/") or "//" in path:
        raise CatalogError(f"Invalid path: {path!r}")
    if path.rstrip("/") + "/" not in META_ROOTS and not path.startswith(META_ROOTS):
        raise CatalogError(f"Only paths under: {', '.join(META_ROOTS)}")
    if _META_DENY.search(path) or path.startswith(("/root", "/etc/pve/priv")):
        raise CatalogError(f"Refused: {path!r}")
    return path


META_PATH = check_meta_path
USER = _pattern(r"[a-z_][a-z0-9_-]{0,31}", "user name")
SCHEME = _pattern(r"https?", "scheme (http or https)")
# docker logs --since/--until: an RFC3339 time or a relative age like 30m.
LOG_TIME = _pattern(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(:\d{2}(\.\d{1,9})?)?(Z|[+-]\d{2}:\d{2})?|\d{1,6}[smhd]", "time (RFC3339 or 30m)")
QBIT_CATEGORY = _pattern(r"[A-Za-z0-9 _.-]{1,64}", "qBittorrent category")
GREP = _pattern(r"[^\x00-\x1f\x7f]{1,100}", "grep (a fixed string of 1-100 printable characters)")


# --- operations -----------------------------------------------------------------


@dataclass(frozen=True)
class Op:
    description: str
    params: dict[str, Callable[[str], str]]
    defaults: dict[str, str]
    # Left out of the request when not given, so targets with an older ib-diag still accept it.
    optional: frozenset[str] = frozenset()


OPS: dict[str, Op] = {
    "logs": Op("Last lines of a systemd unit journal.", {"unit": UNIT, "lines": LINES}, {"lines": "200"}),
    "docker_logs": Op(
        "Last lines of a Docker container log, optionally between since and until; with grep (a fixed string) "
        "the whole window is searched and the last `lines` matching lines of stdout and stderr are kept.",
        {"container": CONTAINER, "lines": LINES, "since": LOG_TIME, "until": LOG_TIME, "grep": GREP},
        {"lines": "200"},
        frozenset({"since", "until", "grep"}),
    ),
    "service_status": Op("systemctl status of a unit.", {"unit": UNIT}, {}),
    "docker_ps": Op("All Docker containers with image, state and ports.", {}, {}),
    "docker_inspect": Op("docker inspect of a container, without its environment.", {"container": CONTAINER}, {}),
    "disk_usage": Op("Mounted filesystems and their usage.", {}, {}),
    "memory": Op("Memory and swap usage.", {}, {}),
    "zpool_status": Op("ZFS pool health (Proxmox host).", {}, {}),
    "smart": Op("SMART health of a disk (Proxmox host).", {"device": DEVICE}, {}),
    "listening_ports": Op("TCP/UDP listening sockets and their processes.", {}, {}),
    "http_check": Op(
        "HTTP status and headers of a service on the target (loopback, or one of its own addresses); "
        "with scheme=https and sni the request carries that name (SNI and Host), as a browser would.",
        {"port": PORT, "path": URL_PATH, "host": IPV4, "scheme": SCHEME, "sni": HOSTNAME, "host_header": HOSTNAME},
        {"path": "/"},
        frozenset({"host", "scheme", "sni", "host_header"}),
    ),
    "tls_check": Op(
        "TLS certificate a service on the target presents for a name: subject, issuer, validity, SAN, verification.",
        {"sni": HOSTNAME, "port": PORT, "host": IPV4},
        {"port": "443"},
        frozenset({"host"}),
    ),
    "qbit_torrents": Op(
        "Torrents of the qBittorrent on the target (one local GET to its WebUI API, no credentials: it trusts "
        "local subnets): name, hash, category, state, progress, save_path, added_on. Optional category and a "
        "case-insensitive name filter.",
        {"port": PORT, "filter_category": QBIT_CATEGORY, "name_contains": GREP},
        {"port": "8080"},
        frozenset({"filter_category", "name_contains"}),
    ),
    "file_owner": Op("Owner uid:gid, mode and type of a path (no content).", {"path": META_PATH}, {}),
    "list_dir": Op("Directory listing with numeric owners and modes (ls -lan, no content).", {"path": META_PATH}, {}),
    "user_id": Op("uid, gid and groups of a user (id).", {"user": USER}, {}),
    "read_file": Op("A text file under the allowed trees (credentials are refused).", {"path": READ_PATH}, {}),
    "services": Op("Running systemd services.", {}, {}),
    "compose_projects": Op("Docker Compose projects and their config files.", {}, {}),
    "os_info": Op("OS release, kernel and uptime.", {}, {}),
    "host_key": Op("The public ed25519 SSH host key (for enrollment; never a private key).", {}, {}),
    "apt_status": Op("Upgradable and held packages, and the APT sources (as of the last apt update).", {}, {}),
    "network": Op("Interface addresses, routes and DNS resolvers.", {}, {}),
    "dns_lookup": Op("Resolve a hostname with the target's resolvers.", {"name": HOSTNAME}, {}),
    "egress_check": Op("HTTPS reachability of a package or image host from the target.", {"host": _egress_host}, {}),
}


def validate(op: str, args: dict[str, str]) -> dict[str, str]:
    """Return the full, validated arguments for `op` or raise CatalogError."""
    spec = OPS.get(op)
    if spec is None:
        raise CatalogError(f"Unknown operation {op!r}. Available: {', '.join(sorted(OPS))}")
    unknown = set(args) - set(spec.params)
    if unknown:
        raise CatalogError(f"Unknown parameter(s) for {op}: {', '.join(sorted(unknown))}")
    values = {**spec.defaults, **{k: str(v) for k, v in args.items()}}
    missing = set(spec.params) - spec.optional - set(values)
    if missing:
        raise CatalogError(f"Missing parameter(s) for {op}: {', '.join(sorted(missing))}")
    return {name: check(values[name]) for name, check in spec.params.items() if name in values}


def encode(op: str, args: dict[str, str], ctid: int | None = None) -> str:
    """Build the SSH command string for a request. Validates first."""
    values = validate(op, args)
    words = (["lxc", CTID(str(ctid))] if ctid is not None else []) + [op]
    words += [f"{k}={v}" for k, v in values.items()]
    return shlex.join(words)


def decode(command: str) -> tuple[int | None, str, dict[str, str]]:
    """Parse SSH_ORIGINAL_COMMAND into (ctid, op, validated args)."""
    if len(command) > 1024 or any(c in command for c in "\x00\r\n"):
        raise CatalogError("Invalid request")
    try:
        words = shlex.split(command)
    except ValueError as exc:
        raise CatalogError("Invalid quoting") from exc
    ctid = None
    if len(words) >= 2 and words[0] == "lxc":
        ctid = int(CTID(words[1]))
        words = words[2:]
    if not words:
        raise CatalogError("Missing operation")
    op, rest = words[0], words[1:]
    if op not in OPS:
        raise CatalogError(f"Unknown operation {op!r}. Available: {', '.join(sorted(OPS))}")
    args: dict[str, str] = {}
    for word in rest:
        key, sep, value = word.partition("=")
        if not sep or key in args:
            raise CatalogError(f"Invalid argument {word!r}; use key=value once per key")
        args[key] = value
    return ctid, op, validate(op, args)


# --- execution (target side) -------------------------------------------------------

Exec = Callable[..., tuple[int, str, str]]  # (argv, data: bytes | None = None)


def _exec(argv: list[str], data: bytes | None = None) -> tuple[int, str, str]:
    try:
        proc = subprocess.run(
            argv,
            input=data if data is not None else b"",
            capture_output=True,
            env=_ENV,
            timeout=TIMEOUT_SECONDS,
            check=False,
        )
    except FileNotFoundError:
        return 127, "", f"{argv[0]} is not installed on this target"
    except subprocess.TimeoutExpired:
        return 124, "", f"Timed out after {TIMEOUT_SECONDS}s"
    out = proc.stdout[:MAX_OUTPUT].decode("utf-8", errors="replace")
    if len(proc.stdout) > MAX_OUTPUT:
        out += "\n[... output truncated ...]"
    return proc.returncode, out, proc.stderr[:8192].decode("utf-8", errors="replace")


def _strip_env(raw: str) -> str:
    items = json.loads(raw)
    for item in items:
        item.get("Config", {}).pop("Env", None)
    return json.dumps(items, indent=1)


def run(ctid: int | None, op: str, a: dict[str, str], exec_fn: Exec = _exec) -> tuple[int, str, str]:
    """Execute a validated request. Every command is a fixed argv, never a shell string."""
    prefix = ["pct", "exec", str(ctid), "--"] if ctid is not None else []

    def sh(*argv: str) -> tuple[int, str, str]:
        return exec_fn(prefix + list(argv))

    if op == "logs":
        return sh("journalctl", "--no-pager", "-o", "short-iso", "-u", a["unit"], "-n", a["lines"])
    if op == "docker_logs":
        window = [w for k in ("since", "until") if k in a for w in (f"--{k}", a[k])]
        if "grep" not in a:
            return sh("docker", "logs", "--timestamps", *window, "--tail", a["lines"], a["container"])
        # shortcut: grep sees at most MAX_OUTPUT of the window; narrow it with since/until on very long logs.
        code, out, err = sh("docker", "logs", "--timestamps", *window, "--tail", "all", a["container"])
        if code != 0:
            return code, "", err
        hits = sorted(line for line in (out + "\n" + err).splitlines() if a["grep"] in line)  # timestamps sort
        return 0, "\n".join(hits[-int(a["lines"]):]) + ("\n" if hits else ""), ""
    if op == "service_status":
        return sh("systemctl", "status", "--no-pager", "--full", "--lines=30", a["unit"])
    if op == "docker_ps":
        return sh("docker", "ps", "--all", "--no-trunc", "--format", "{{json .}}")
    if op == "docker_inspect":
        code, out, err = sh("docker", "inspect", "--type", "container", a["container"])
        if code != 0:
            return code, "", err
        try:
            return 0, _strip_env(out), err
        except (ValueError, AttributeError, TypeError):
            return 1, "", "Unexpected docker inspect output"
    if op == "disk_usage":
        return sh("df", "-hT", "-x", "tmpfs", "-x", "devtmpfs", "-x", "overlay")
    if op == "memory":
        return sh("free", "-h")
    if op == "zpool_status":
        return sh("zpool", "status", "-v")
    if op == "smart":
        return sh("smartctl", "-H", "-A", "-i", a["device"])
    if op == "listening_ports":
        return sh("ss", "-tulpnH")
    def own_address(host: str) -> str | None:
        """None when `host` is loopback or an address of this target, else the refusal."""
        if host == "127.0.0.1":
            return None
        # Only the target's own addresses: this is not a way to probe other machines.
        code, out, err = sh("ip", "-o", "-4", "addr", "show")
        if code != 0:
            return err or "Cannot read the target's addresses"
        if host not in re.findall(r"\binet ([0-9.]+)[/ ]", out):
            return f"{host} is not an address of this target"
        return None

    if op == "http_check":
        host = a.get("host", "127.0.0.1")
        refused = own_address(host)
        if refused:
            return 1, "", refused
        scheme, name = a.get("scheme", "http"), a.get("sni")
        argv = ["curl", "-sS", "-o", "/dev/null", "-D", "-", "--max-time", "5", "--max-redirs", "0"]
        if name:
            # The name resolves to the checked address only: SNI and Host are that name, the socket stays local.
            argv += ["--resolve", f"{name}:{a['port']}:{host}"]
            url = f"{scheme}://{name}:{a['port']}{a['path']}"
        else:
            url = f"{scheme}://{host}:{a['port']}{a['path']}"
        if a.get("host_header"):
            argv += ["-H", f"Host: {a['host_header']}"]
        return sh(*argv, url)
    if op == "qbit_torrents":
        url = f"http://127.0.0.1:{a['port']}/api/v2/torrents/info"
        if "filter_category" in a:
            url += "?category=" + urllib.parse.quote(a["filter_category"])
        code, out, err = sh("curl", "-sS", "--max-time", "10", "--max-redirs", "0", url)  # a plain GET, nothing else
        try:
            items = json.loads(out) if code == 0 else None
        except ValueError:
            items = None
        if not isinstance(items, list):
            return code or 1, "", (err.strip() or out.strip() or "No answer")[:500]
        keep = ("name", "hash", "category", "state", "progress", "save_path", "added_on")
        needle = a.get("name_contains", "").lower()
        torrents = [{k: t.get(k) for k in keep} for t in items if isinstance(t, dict) and needle in str(t.get("name", "")).lower()]
        return 0, json.dumps({"count": len(torrents), "torrents": torrents}, ensure_ascii=False, indent=1), ""
    if op == "tls_check":
        host = a.get("host", "127.0.0.1")
        refused = own_address(host)
        if refused:
            return 1, "", refused
        code, out, err = sh(
            "openssl", "s_client", "-connect", f"{host}:{a['port']}", "-servername", a["sni"],
            "-verify_hostname", a["sni"], "-showcerts",
        )  # fmt: skip
        pem = re.search(r"-----BEGIN CERTIFICATE-----.+?-----END CERTIFICATE-----", out, re.DOTALL)
        if not pem:
            return code or 1, "", (err.strip() or "No certificate received")[-2000:]
        verify = re.findall(r"Verify return code: .*", out)
        c2, cert, e2 = exec_fn(
            prefix + ["openssl", "x509", "-noout", "-subject", "-issuer", "-startdate", "-enddate", "-ext", "subjectAltName"],
            pem.group(0).encode(),
        )
        if c2 != 0:
            return c2, "", e2
        return 0, cert + "".join(f"{line}\n" for line in verify[-1:]), ""
    if op == "file_owner":
        return sh("stat", "-c", "%u:%g %a %F %n", "--", a["path"])
    if op == "list_dir":
        return sh("ls", "-lan", "--time-style=long-iso", "--", a["path"])
    if op == "user_id":
        return sh("id", "--", a["user"])
    if op == "services":
        return sh("systemctl", "list-units", "--type=service", "--state=running", "--no-pager", "--no-legend", "--plain")
    if op == "compose_projects":
        return sh("docker", "compose", "ls", "--all", "--format", "json")
    if op == "os_info":
        parts = []
        for argv in (("cat", "/etc/os-release"), ("uname", "-srm"), ("uptime", "-p")):
            code, out, err = sh(*argv)
            parts.append(out if code == 0 else f"[{argv[0]}: {err.strip()}]")
        return 0, "\n".join(parts), ""
    if op == "network":
        parts = []
        for argv in (("ip", "-br", "addr"), ("ip", "route"), ("cat", "/etc/resolv.conf")):
            code, out, err = sh(*argv)
            parts.append(out if code == 0 else f"[{' '.join(argv)}: {err.strip()}]")
        return 0, "\n".join(parts), ""
    if op == "host_key":
        return sh("cat", "/etc/ssh/ssh_host_ed25519_key.pub")
    if op == "apt_status":
        parts = []
        for argv in (
            ("apt", "list", "--upgradable"),
            ("apt-mark", "showhold"),
            ("grep", "-rhE", "^(deb|URIs|Suites|Components)", "/etc/apt/sources.list", "/etc/apt/sources.list.d"),
        ):
            code, out, err = sh(*argv)
            parts.append(out if out or code == 0 else f"[{argv[0]}: {err.strip()}]")
        return 0, "\n".join(parts), ""
    if op == "dns_lookup":
        return sh("getent", "ahostsv4", a["name"])
    if op == "egress_check":
        return sh(
            "curl", "-sS", "-o", "/dev/null", "-w", "%{http_code} %{remote_ip} %{time_total}s\n",
            "--max-time", "8", "--max-redirs", "0", f"https://{a['host']}/",
        )  # fmt: skip
    if op == "read_file":
        # Resolve symlinks first and check the real target again: a link must not lead to a secret.
        code, real, err = sh("readlink", "-e", "--", a["path"])
        if code != 0:
            return code, "", err or "File not found"
        real = real.strip()
        check_read_path(real)
        code, kind, err = sh("stat", "-c", "%F", "--", real)
        if code != 0 or kind.strip() != "regular file":
            return 1, "", f"Not a regular file: {a['path']}"
        code, out, err = sh("head", "-c", str(MAX_FILE_BYTES), "--", real)
        if "\x00" in out:
            return 1, "", "Binary file refused"
        return code, out, err
    raise CatalogError(f"Unknown operation {op!r}")


def main() -> int:
    try:
        ctid, op, args = decode(os.environ.get("SSH_ORIGINAL_COMMAND", ""))
        code, out, err = run(ctid, op, args)
    except CatalogError as exc:
        print(f"ib-diag: {exc}", file=sys.stderr)
        return 2
    sys.stdout.write(out)
    sys.stderr.write(err)
    return code


if __name__ == "__main__":
    sys.exit(main())
