"""The dispatcher is the real boundary on every target: test it directly."""

import pytest

from app.catalog import ib_diag
from app.catalog.ib_diag import CatalogError, decode, encode, run


def test_encode_and_decode_round_trip_with_defaults():
    command = encode("logs", {"unit": "nginx.service"}, ctid=101)
    assert command == "lxc 101 logs unit=nginx.service lines=200"
    assert decode(command) == (101, "logs", {"unit": "nginx.service", "lines": "200"})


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
def test_rejects_requests_outside_the_catalog(op, args):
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


class FakeExec:
    def __init__(self, responses=None):
        self.calls = []
        self.responses = responses or {}

    def __call__(self, argv):
        self.calls.append(argv)
        for needle, response in self.responses.items():
            if needle in argv:
                return response
        return 0, "ok", ""


def test_lxc_requests_run_inside_the_container_with_pct_exec():
    fake = FakeExec()
    run(101, "logs", {"unit": "nginx", "lines": "10"}, fake)
    assert fake.calls == [["pct", "exec", "101", "--", "journalctl", "--no-pager", "-o", "short-iso", "-u", "nginx", "-n", "10"]]


def test_read_file_rechecks_the_resolved_symlink_target():
    fake = FakeExec({"readlink": (0, "/etc/ssh/ssh_host_ed25519_key\n", "")})
    with pytest.raises(CatalogError):
        run(None, "read_file", {"path": "/etc/innocent.conf"}, fake)
    assert not any("head" in call for call in fake.calls)


def test_read_file_refuses_binary_and_non_regular_files():
    links = {"readlink": (0, "/etc/a\n", "")}
    assert run(None, "read_file", {"path": "/etc/a"}, FakeExec({**links, "stat": (0, "directory\n", "")}))[0] == 1
    binary = FakeExec({**links, "stat": (0, "regular file\n", ""), "head": (0, "ELF\x00\x01", "")})
    assert run(None, "read_file", {"path": "/etc/a"}, binary)[2] == "Binary file refused"


def test_docker_inspect_drops_the_environment():
    raw = '[{"Name": "/web", "Config": {"Env": ["DB_PASSWORD=x"], "Image": "nginx"}}]'
    code, out, _ = run(None, "docker_inspect", {"container": "web"}, FakeExec({"inspect": (0, raw, "")}))
    assert code == 0
    assert "DB_PASSWORD" not in out and '"Image": "nginx"' in out


def test_main_reports_invalid_requests_with_exit_code_2(monkeypatch, capsys):
    monkeypatch.setenv("SSH_ORIGINAL_COMMAND", "bash -i")
    assert ib_diag.main() == 2
    assert "Unknown operation" in capsys.readouterr().err


def test_inventory_operations_for_the_doc_scan_use_fixed_commands():
    fake = FakeExec()
    run(None, "services", {}, fake)
    run(101, "compose_projects", {}, fake)
    assert fake.calls[0][:3] == ["systemctl", "list-units", "--type=service"]
    assert fake.calls[1] == ["pct", "exec", "101", "--", "docker", "compose", "ls", "--all", "--format", "json"]
    code, out, _ = run(None, "os_info", {}, FakeExec())
    assert code == 0 and out.count("ok") == 3


def test_http_check_without_host_keeps_the_loopback_request():
    assert encode("http_check", {"port": "80"}) == "http_check port=80 path=/"
    fake = FakeExec()
    run(None, "http_check", {"port": "80", "path": "/"}, fake)
    assert fake.calls[-1][-1] == "http://127.0.0.1:80/"
    assert not any(call[0] == "ip" for call in fake.calls)


IP_ADDR = "1: lo    inet 127.0.0.1/8 scope host lo\n2: ens18    inet 10.90.0.40/24 brd 10.90.0.255 scope global ens18\n"


def test_http_check_reaches_an_address_of_the_target_itself():
    _, op, args = decode(encode("http_check", {"port": "8080", "path": "/alive", "host": "10.90.0.40"}))
    fake = FakeExec({"addr": (0, IP_ADDR, "")})
    run(101, op, args, fake)
    assert fake.calls[0] == ["pct", "exec", "101", "--", "ip", "-o", "-4", "addr", "show"]
    assert fake.calls[1][-1] == "http://10.90.0.40:8080/alive"


def test_http_check_refuses_addresses_the_target_does_not_own():
    fake = FakeExec({"addr": (0, IP_ADDR, "")})
    code, _, err = run(None, "http_check", {"port": "80", "path": "/", "host": "192.168.1.1"}, fake)
    assert code == 1 and "not an address of this target" in err
    assert not any(call[0] == "curl" for call in fake.calls)


@pytest.mark.parametrize("host", ["example.com", "10.0.0.300", "10.0.0.1;id", "::1", "10.0.0.1:80"])
def test_http_check_host_must_be_an_ipv4_literal(host):
    with pytest.raises(CatalogError):
        encode("http_check", {"port": "80", "host": host})


def test_network_reports_addresses_routes_and_resolvers():
    fake = FakeExec()
    code, out, _ = run(101, "network", {}, fake)
    assert code == 0 and out.count("ok") == 3
    assert [call[4:] for call in fake.calls] == [["ip", "-br", "addr"], ["ip", "route"], ["cat", "/etc/resolv.conf"]]


def test_dns_lookup_resolves_one_name_with_getent():
    fake = FakeExec()
    run(None, *decode(encode("dns_lookup", {"name": "deb.debian.org"}))[1:], fake)
    assert fake.calls == [["getent", "ahostsv4", "deb.debian.org"]]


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


@pytest.mark.parametrize("host", ["１.2.3.4", "1٢7.0.0.1"])
def test_http_check_host_accepts_only_ascii_digits(host):
    with pytest.raises(CatalogError):
        encode("http_check", {"port": "80", "host": host})


def test_http_check_accepts_the_local_side_of_point_to_point_links():
    fake = FakeExec({"addr": (0, "3: wg0    inet 10.8.0.1 peer 10.8.0.2/32 scope global wg0\n", "")})
    assert run(None, "http_check", {"port": "80", "path": "/", "host": "10.8.0.1"}, fake)[0] == 0
    assert run(None, "http_check", {"port": "80", "path": "/", "host": "10.8.0.2"}, fake)[0] == 1


def test_apt_status_reports_upgradable_held_and_sources():
    fake = FakeExec()
    code, out, _ = run(None, "apt_status", {}, fake)
    assert code == 0 and out.count("ok") == 3
    assert [call[:2] for call in fake.calls] == [["apt", "list"], ["apt-mark", "showhold"], ["grep", "-rhE"]]


def test_host_key_prints_only_the_public_ed25519_key():
    fake = FakeExec()
    run(101, *decode(encode("host_key", {}, ctid=101))[1:], fake)
    assert fake.calls == [["pct", "exec", "101", "--", "cat", "/etc/ssh/ssh_host_ed25519_key.pub"]]
