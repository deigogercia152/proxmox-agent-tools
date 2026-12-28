"""The dispatcher is the real boundary on every target: test it directly."""

import json

import pytest

from app.catalog import ib_diag
from app.catalog.ib_diag import CatalogError, decode, encode, run, validate


def test_encode_and_decode_round_trip_and_fill_in_the_defaults():
    ctid, op, args = decode(encode("logs", {"unit": "nginx.service"}, ctid=101))
    assert (ctid, op, args["unit"]) == (101, "logs", "nginx.service")
    assert "lines" in args


@pytest.mark.parametrize(
    ("op", "args"),
    [
        ("logs", {"unit": "-x"}),
        ("logs", {"unit": "a;b"}),
        ("logs", {"unit": "x", "lines": "99999"}),
        ("docker_logs", {"container": "--help"}),
        ("smart", {"device": "/dev/sda;id"}),
        ("http_check", {"port": "0"}),
        ("http_check", {"port": "80", "path": "nope"}),
        ("docker_ps", {"extra": "1"}),
        ("service_status", {}),
        ("rm", {}),
    ],
)
def test_encode_rejects_requests_outside_the_catalog(op, args):
    with pytest.raises(CatalogError):
        encode(op, args)


@pytest.mark.parametrize(
    "path",
    [
        "/etc/shadow",
        "/etc/gshadow",
        "/opt/app/.env",
        "/opt/app/.env.production",
        "/opt/app/api_key.txt",
        "/opt/app/client_secret.json",
        "/srv/vault/token",
        "/home/u/.ssh/config",
        "/etc/ssh/ssh_host_ed25519_key",
        "/etc/pve/priv/authkey.key",
        "/etc/ssl/private/site.pem",
        "/root/notes.txt",
        "/proc/1/environ",
        "/home/u/.bash_history",
        "/home/u/.netrc",
        "/home/u/.pgpass",
        "/etc/../root/x",
        "/etc//shadow",
        "relative/path",
    ],
)
def test_read_file_refuses_secrets_and_paths_outside_the_allowlist(path):
    with pytest.raises(CatalogError):
        encode("read_file", {"path": path})


@pytest.mark.parametrize("path", ["/etc/nginx/nginx.conf", "/opt/stacks/vaultwarden/docker-compose.yml", "/var/log/syslog"])
def test_read_file_allows_plain_config_and_logs(path):
    assert decode(encode("read_file", {"path": path}))[2] == {"path": path}


@pytest.mark.parametrize(
    "command",
    ["", "logs unit=x; id", "logs unit=x unit=y", "logs unit", "lxc abc logs unit=x", "$(id)", "logs unit=x\nid"],
)
def test_decode_rejects_malformed_or_injected_commands(command):
    with pytest.raises(CatalogError):
        decode(command)


PCT_101 = ["pct", "exec", "101", "--"]


def follows(argv, flag, value):
    """True when `value` is the single argument right after `flag`."""
    return any(a == flag and b == value for a, b in zip(argv, argv[1:]))


class FakeExec:
    def __init__(self, responses=None):
        self.calls = []
        self.inputs = []
        self.responses = responses or {}

    def __call__(self, argv, data=None):
        self.calls.append(argv)
        self.inputs.append(data)
        for needle, response in self.responses.items():
            if needle in argv:
                return response
        return 0, "ok", ""


def test_lxc_requests_run_inside_the_container_with_each_value_as_one_argument():
    fake = FakeExec()
    run(101, "logs", {"unit": "nginx", "lines": "10"}, fake)
    [argv] = fake.calls
    assert argv[:5] == PCT_101 + ["journalctl"]
    assert follows(argv, "-u", "nginx") and follows(argv, "-n", "10")


def test_read_file_rechecks_the_resolved_symlink_target():
    fake = FakeExec({"readlink": (0, "/etc/ssh/ssh_host_ed25519_key\n", "")})
    with pytest.raises(CatalogError):
        run(None, "read_file", {"path": "/etc/innocent.conf"}, fake)
    assert not any("head" in call for call in fake.calls)


def test_read_file_refuses_binary_and_non_regular_files():
    links = {"readlink": (0, "/etc/a\n", "")}
    assert run(None, "read_file", {"path": "/etc/a"}, FakeExec({**links, "stat": (0, "directory\n", "")}))[0] == 1
    binary = FakeExec({**links, "stat": (0, "regular file\n", ""), "head": (0, "ELF\x00\x01", "")})
    code, out, _ = run(None, "read_file", {"path": "/etc/a"}, binary)
    assert code == 1 and "ELF" not in out


def test_docker_inspect_drops_the_environment():
    raw = '[{"Name": "/web", "Config": {"Env": ["DB_PASSWORD=x"], "Image": "nginx"}}]'
    code, out, _ = run(None, "docker_inspect", {"container": "web"}, FakeExec({"inspect": (0, raw, "")}))
    assert code == 0
    assert "DB_PASSWORD" not in out and "nginx" in out


def test_main_reports_invalid_requests_with_exit_code_2(monkeypatch, capsys):
    monkeypatch.setenv("SSH_ORIGINAL_COMMAND", "bash -i")
    assert ib_diag.main() == 2
    assert "bash" in capsys.readouterr().err


def test_inventory_operations_for_the_doc_scan_use_fixed_commands():
    fake = FakeExec()
    run(None, "services", {}, fake)
    run(101, "compose_projects", {}, fake)
    assert fake.calls[0][0] == "systemctl"
    assert fake.calls[1][:7] == PCT_101 + ["docker", "compose", "ls"]
    assert run(None, "os_info", {}, FakeExec())[0] == 0


def test_http_check_without_host_requests_loopback_without_reading_addresses():
    _, op, args = decode(encode("http_check", {"port": "80"}))
    assert "host" not in args
    fake = FakeExec()
    run(None, op, args, fake)
    assert fake.calls[-1][-1] == "http://127.0.0.1:80/"
    assert not any(call[0] == "ip" for call in fake.calls)


IP_ADDR = "1: lo    inet 127.0.0.1/8 scope host lo\n2: ens18    inet 10.90.0.40/24 brd 10.90.0.255 scope global ens18\n"


def test_http_check_reaches_an_address_of_the_target_itself():
    _, op, args = decode(encode("http_check", {"port": "8080", "path": "/alive", "host": "10.90.0.40"}))
    fake = FakeExec({"addr": (0, IP_ADDR, "")})
    run(101, op, args, fake)
    assert fake.calls[0][:5] == PCT_101 + ["ip"] and "addr" in fake.calls[0]
    assert fake.calls[-1][-1] == "http://10.90.0.40:8080/alive"


def test_http_check_refuses_addresses_the_target_does_not_own():
    fake = FakeExec({"addr": (0, IP_ADDR, "")})
    code, _, err = run(None, "http_check", {"port": "80", "path": "/", "host": "192.168.1.1"}, fake)
    assert code == 1 and "192.168.1.1" in err
    assert not any(call[0] == "curl" for call in fake.calls)


@pytest.mark.parametrize("host", ["example.com", "10.0.0.300", "10.0.0.1;id", "::1", "10.0.0.1:80", "１.2.3.4", "1٢7.0.0.1"])
def test_http_check_host_must_be_an_ipv4_literal(host):
    with pytest.raises(CatalogError):
        encode("http_check", {"port": "80", "host": host})


def test_network_reports_addresses_routes_and_resolvers_from_inside_the_container():
    fake = FakeExec()
    assert run(101, "network", {}, fake)[0] == 0
    assert all(call[:4] == PCT_101 for call in fake.calls)
    commands = [call[4:] for call in fake.calls]
    assert any("addr" in c for c in commands) and any("route" in c for c in commands)
    assert any("/etc/resolv.conf" in c for c in commands)


def test_dns_lookup_resolves_one_name_as_the_last_argument_of_getent():
    fake = FakeExec()
    run(None, *decode(encode("dns_lookup", {"name": "deb.debian.org"}))[1:], fake)
    [argv] = fake.calls
    assert argv[0] == "getent" and argv[-1] == "deb.debian.org"


@pytest.mark.parametrize("name", ["-x", "a b", "a;id", "$(id)", "a..b", "x" * 254])
def test_dns_lookup_refuses_anything_but_a_hostname(name):
    with pytest.raises(CatalogError):
        encode("dns_lookup", {"name": name})


def test_egress_check_probes_https_on_an_allowlisted_host():
    fake = FakeExec()
    run(None, *decode(encode("egress_check", {"host": "registry-1.docker.io"}))[1:], fake)
    assert fake.calls[0][0] == "curl" and fake.calls[0][-1] == "https://registry-1.docker.io/"


@pytest.mark.parametrize("host", ["example.com", "deb.debian.org.evil.com", "10.0.0.1"])
def test_egress_check_refuses_hosts_outside_the_allowlist(host):
    with pytest.raises(CatalogError):
        encode("egress_check", {"host": host})


def test_http_check_accepts_the_local_side_of_point_to_point_links():
    fake = FakeExec({"addr": (0, "3: wg0    inet 10.8.0.1 peer 10.8.0.2/32 scope global wg0\n", "")})
    assert run(None, "http_check", {"port": "80", "path": "/", "host": "10.8.0.1"}, fake)[0] == 0
    assert run(None, "http_check", {"port": "80", "path": "/", "host": "10.8.0.2"}, fake)[0] == 1


def test_apt_status_only_queries_upgradable_held_and_sources():
    fake = FakeExec()
    assert run(None, "apt_status", {}, fake)[0] == 0
    assert ["apt", "list", "--upgradable"] in fake.calls and ["apt-mark", "showhold"] in fake.calls
    assert any("/etc/apt/sources.list" in call for call in fake.calls)
    assert not any(word in call for call in fake.calls for word in ("install", "upgrade", "update", "remove"))


def test_host_key_reads_only_the_public_ed25519_key_inside_the_container():
    fake = FakeExec()
    run(101, *decode(encode("host_key", {}, ctid=101))[1:], fake)
    [argv] = fake.calls
    assert argv[:4] == PCT_101 and argv[-1] == "/etc/ssh/ssh_host_ed25519_key.pub"


# --- owners, users, TLS (2026-10-27) -------------------------------------------------------------


def test_file_owner_and_list_dir_show_metadata_with_fixed_commands():
    fake = FakeExec()
    run(101, *decode(encode("file_owner", {"path": "/dev/dri/renderD128"}))[1:], fake)
    run(None, *decode(encode("list_dir", {"path": "/srv/appdata/jellyfin"}))[1:], fake)
    assert fake.calls[0] == PCT_101 + ["stat", "-c", "%u:%g %a %F %n", "--", "/dev/dri/renderD128"]
    assert fake.calls[1][:2] == ["ls", "-lan"] and fake.calls[1][-1] == "/srv/appdata/jellyfin"


@pytest.mark.parametrize("path", ["/root/.ssh", "/home/u/.ssh", "/etc/pve/priv", "/proc/1/environ", "/srv/../root", "relative"])
def test_metadata_paths_outside_the_allowed_trees_are_refused(path):
    with pytest.raises(CatalogError):
        encode("list_dir", {"path": path})


def test_user_id_takes_only_a_user_name():
    fake = FakeExec()
    run(None, "user_id", validate("user_id", {"user": "jellyfin"}), fake)
    assert fake.calls[0] == ["id", "--", "jellyfin"]
    for bad in ("root;id", "-u", "Ünicode", "a b"):
        with pytest.raises(CatalogError):
            validate("user_id", {"user": bad})


def test_https_check_with_sni_resolves_the_name_to_the_checked_address_only():
    args = validate("http_check", {"port": "443", "scheme": "https", "sni": "karlingas-share.example.ts.net", "host": "10.90.0.40"})
    fake = FakeExec({"addr": (0, IP_ADDR, "")})
    run(None, "http_check", args, fake)
    curl = fake.calls[-1]
    assert curl[curl.index("--resolve") + 1] == "karlingas-share.example.ts.net:443:10.90.0.40"
    assert curl[-1] == "https://karlingas-share.example.ts.net:443/"


def test_http_check_can_send_a_host_header():
    fake = FakeExec()
    run(None, "http_check", validate("http_check", {"port": "80", "host_header": "jellyfin.lan"}), fake)
    assert fake.calls[-1][-3:] == ["-H", "Host: jellyfin.lan", "http://127.0.0.1:80/"]


def test_https_with_sni_still_refuses_other_machines():
    fake = FakeExec({"addr": (0, IP_ADDR, "")})
    code, _, err = run(None, "http_check", validate("http_check", {"port": "443", "sni": "x.ts.net", "host": "1.1.1.1"}), fake)
    assert code == 1 and not any(c[0] == "curl" for c in fake.calls)


PEM = "-----BEGIN CERTIFICATE-----\nMIIB\n-----END CERTIFICATE-----"


def test_tls_check_reads_the_certificate_of_the_name_and_parses_it_from_stdin():
    s_client = (0, f"CONNECTED\n{PEM}\nVerify return code: 0 (ok)\n", "")
    x509 = (0, "subject=CN = share.ts.net\nnotAfter=Jan 25 00:00:00 2027 GMT\nX509v3 Subject Alternative Name:\n    DNS:share.ts.net\n", "")
    fake = FakeExec({"s_client": s_client, "x509": x509})
    code, out, _ = run(None, "tls_check", validate("tls_check", {"sni": "share.ts.net"}), fake)
    assert code == 0 and "DNS:share.ts.net" in out and "notAfter" in out and "Verify return code: 0 (ok)" in out
    connect = fake.calls[0]
    assert connect[connect.index("-connect") + 1] == "127.0.0.1:443" and "share.ts.net" in connect
    assert fake.inputs[1] == PEM.encode()  # the certificate goes to x509 on stdin, never through a shell


def test_tls_check_without_a_certificate_reports_the_error():
    fake = FakeExec({"s_client": (1, "", "connect: Connection refused")})
    code, _, err = run(None, "tls_check", validate("tls_check", {"sni": "share.ts.net", "port": "8443"}), fake)
    assert code == 1 and "refused" in err


def test_docker_logs_without_a_window_reads_the_last_lines_as_before():
    fake = FakeExec()
    run(None, "docker_logs", validate("docker_logs", {"container": "web"}), exec_fn=fake)
    assert fake.calls == [["docker", "logs", "--timestamps", "--tail", "200", "web"]]


def test_docker_logs_since_and_until_choose_the_window():
    fake = FakeExec()
    args = validate("docker_logs", {"container": "web", "since": "2026-11-28T20:56:00Z", "until": "30m"})
    run(None, "docker_logs", args, exec_fn=fake)
    argv = fake.calls[0]
    assert follows(argv, "--since", "2026-11-28T20:56:00Z") and follows(argv, "--until", "30m")
    assert argv[-1] == "web" and follows(argv, "--tail", "200")


def test_docker_logs_grep_keeps_the_last_matching_lines_of_both_streams_in_time_order():
    out = "2026-11-28T20:56:01Z S17E02 queued\n2026-11-28T20:56:03Z S18 done\n2026-11-28T20:56:05Z S17E03 queued\n"
    err = "2026-11-28T20:56:02Z warn S17E02 [x]\n"
    fake = FakeExec({"logs": (0, out, err)})
    code, stdout, stderr = run(None, "docker_logs", validate("docker_logs", {"container": "web", "grep": "S17", "lines": "2"}), exec_fn=fake)
    assert follows(fake.calls[0], "--tail", "all")  # grep searches the whole window, then keeps `lines` matches
    assert (code, stderr) == (0, "")
    assert stdout.splitlines() == ["2026-11-28T20:56:02Z warn S17E02 [x]", "2026-11-28T20:56:05Z S17E03 queued"]


def test_docker_logs_grep_is_a_fixed_string_not_a_regex():
    fake = FakeExec({"logs": (0, "t1 a.c\nt2 abc\n", "")})
    _, stdout, _ = run(None, "docker_logs", validate("docker_logs", {"container": "web", "grep": "a.c"}), exec_fn=fake)
    assert stdout.splitlines() == ["t1 a.c"]


@pytest.mark.parametrize(
    "args",
    [{"since": "yesterday"}, {"until": "--help"}, {"since": "2026-11-28 20:56"}, {"grep": ""}, {"grep": "x" * 101}, {"grep": "a\tb"}],
)
def test_docker_logs_refuses_bad_windows_and_filters(args):
    with pytest.raises(CatalogError):
        encode("docker_logs", {"container": "web", **args})


def test_docker_logs_window_survives_the_wire_format():
    _, op, args = decode(encode("docker_logs", {"container": "web", "since": "10m", "grep": "Download queued"}))
    assert (op, args["since"], args["grep"]) == ("docker_logs", "10m", "Download queued")
    assert "until" not in args  # optional: left out so older targets still accept the request


QBIT = (
    '[{"name": "[One Pace][Long Ring Long Land 01] 1080p", "hash": "aa", "category": "onepace", "state": "stalledDL",'
    ' "progress": 0.5, "save_path": "/data/torrents", "added_on": 1764360000, "tracker": "http://t/announce?pk=SECRET"},'
    ' {"name": "Water Seven 01", "hash": "bb", "category": "onepace", "state": "uploading", "progress": 1,'
    ' "save_path": "/data/torrents", "added_on": 1764350000}]'
)


def test_qbit_torrents_is_one_local_get_and_keeps_only_the_listed_fields():
    fake = FakeExec({"curl": (0, QBIT, "")})
    code, out, _ = run(None, "qbit_torrents", validate("qbit_torrents", {}), exec_fn=fake)
    (argv,) = fake.calls
    assert argv[0] == "curl" and argv[-1] == "http://127.0.0.1:8080/api/v2/torrents/info"
    assert not {"-X", "--request", "-d", "--data", "-F"} & set(argv)  # GET only
    torrents = json.loads(out)["torrents"]
    assert code == 0 and [t["hash"] for t in torrents] == ["aa", "bb"]
    assert set(torrents[0]) == {"name", "hash", "category", "state", "progress", "save_path", "added_on"}
    assert "SECRET" not in out


def test_qbit_torrents_filters_by_category_and_name():
    fake = FakeExec({"curl": (0, QBIT, "")})
    args = validate("qbit_torrents", {"filter_category": "one pace", "name_contains": "long ring", "port": "8090"})
    _, out, _ = run(None, "qbit_torrents", args, exec_fn=fake)
    assert fake.calls[0][-1] == "http://127.0.0.1:8090/api/v2/torrents/info?category=one%20pace"
    assert [t["hash"] for t in json.loads(out)["torrents"]] == ["aa"]


def test_qbit_torrents_reports_a_refused_or_unexpected_answer():
    fake = FakeExec({"curl": (0, "Forbidden", "")})
    code, out, err = run(None, "qbit_torrents", validate("qbit_torrents", {}), exec_fn=fake)
    assert code != 0 and out == "" and "Forbidden" in err


@pytest.mark.parametrize("args", [{"filter_category": "a&b=c"}, {"name_contains": ""}, {"port": "0"}, {"host": "10.0.0.1"}])
def test_qbit_torrents_refuses_bad_filters(args):
    with pytest.raises(CatalogError):
        encode("qbit_torrents", args)
