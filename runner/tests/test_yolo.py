"""Yolo mode: on only through the user's ib-yolo, scoped, time-limited, logged, with limits that always hold."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.core.config import Settings
from app.docs.writer import NoteWriter
from app.inventory.targets import Inventory, parse_inventory
from app.main import create_app
from app.yolo.service import YoloRefused, YoloService

ROOT = Path(__file__).resolve().parents[2]
CLI = ROOT / "scripts" / "ib-yolo"
KEY = "w" * 40
AUTH = {"Authorization": f"Bearer {KEY}"}

INVENTORY = {
    "all": {
        "children": {
            "proxmox": {"hosts": {"pve": {"ansible_host": "10.0.0.2", "ib_kind": "host"}}},
            "vms": {"vars": {"ib_kind": "vm"}, "hosts": {
                "management": {"ansible_host": "10.0.0.5", "ib_vmid": 105},
                "media": {"ansible_host": "10.0.0.20", "ib_vmid": 1001},
                "nas": {"ansible_host": "10.0.0.30", "ib_vmid": 1002},
            }},
        }
    }
}  # fmt: skip


def ib_yolo(tmp_path, *args):
    env = {**os.environ, "IB_YOLO_STATE": str(tmp_path / "state" / "state.json"), "IB_YOLO_LOG": str(tmp_path / "log" / "yolo.log")}
    return subprocess.run([sys.executable, str(CLI), *args], capture_output=True, text=True, env=env, check=False)


class FakeExecutor:
    def __init__(self):
        self.calls = []

    def run(self, target, inv, script, stdin):
        self.calls.append((target.name, script, stdin))
        return 0, "done password=hunter2\n", ""


@pytest.fixture
def yolo(tmp_path):
    vault = tmp_path / "vault"
    (vault / "documentacion").mkdir(parents=True)
    executor, snapshots = FakeExecutor(), []
    service = YoloService(
        state_file=tmp_path / "state" / "state.json",
        log_file=tmp_path / "log" / "yolo.log",
        inventory=lambda: Inventory(parse_inventory(INVENTORY), (105,), ("10.0.0.5",)),
        executor=executor,
        notes=NoteWriter(vault),
        snapshot=lambda target, name: snapshots.append((target.name, name)) or {"snapshot": name},
    )
    return service, executor, snapshots, tmp_path, vault


def test_off_by_default_and_nothing_runs(yolo):
    service, executor, *_ = yolo
    assert service.state() == {"active": False}
    with pytest.raises(YoloRefused, match="Only the user"):
        service.exec("media", "id")
    assert executor.calls == []


def test_the_users_cli_switches_it_on_for_the_scope_only(yolo):
    service, executor, snapshots, tmp_path, vault = yolo
    done = ib_yolo(tmp_path, "on", "--ttl", "30m", "--scope", "media", "--reason", "Migrar caddy a mano")
    assert done.returncode == 0, done.stderr
    state = service.state()
    assert state["active"] and state["scope"] == ["media"] and 1700 < state["remaining_seconds"] <= 1800
    result = service.exec("media", "systemctl restart caddy")
    assert result["exit_code"] == 0 and "hunter2" not in result["stdout"]
    with pytest.raises(YoloRefused, match="not in the Yolo scope"):
        service.exec("nas", "id")
    assert [c[0] for c in executor.calls] == ["media"]
    # one snapshot per guest per activation
    service.exec("media", "id")
    assert snapshots == [("media", f"yolo-{state['id']}")]


def test_everything_is_logged_and_summarized_in_a_change_note(yolo):
    service, _, _, tmp_path, vault = yolo
    ib_yolo(tmp_path, "on", "--scope", "1001", "--reason", "Arreglar DNS")  # by VMID
    service.exec("media", "cat /etc/resolv.conf")
    service.write_file("media", "/etc/dhcp/dhclient.conf", "supersede domain-name-servers 192.168.20.1;\n")
    lines = [json.loads(l) for l in (tmp_path / "log" / "yolo.log").read_text().splitlines()]
    assert [l["action"] for l in lines] == ["exec", "write_file"] and lines[1]["path"] == "/etc/dhcp/dhclient.conf"
    assert "hunter2" not in json.dumps(lines)
    (note,) = (vault / "documentacion" / "cambios").glob("*-yolo-arreglar-dns.md")
    text = note.read_text()
    assert "cat /etc/resolv.conf" in text and "/etc/dhcp/dhclient.conf" in text


@pytest.mark.parametrize(
    "target,command",
    [("pve", "reboot"), ("pve", "systemctl poweroff"), ("media", "pct delsnapshot 1001 ib-x"),
     ("media", "rm -rf /var/lib/vz/dump/*"), ("media", "cat /var/lib/infra-brain/yolo/state.json")],
)  # fmt: skip
def test_limits_hold_even_in_yolo(yolo, target, command):
    service, executor, _, tmp_path, _ = yolo
    ib_yolo(tmp_path, "on", "--scope", "pve,media", "--reason", "pruebas")
    with pytest.raises(YoloRefused, match="even in Yolo"):
        service.exec(target, command)
    assert executor.calls == []
    assert json.loads((tmp_path / "log" / "yolo.log").read_text().splitlines()[-1])["refused"]


def test_a_guest_may_reboot_only_the_host_may_not(yolo):
    service, executor, _, tmp_path, _ = yolo
    ib_yolo(tmp_path, "on", "--scope", "media", "--reason", "pruebas")
    service.exec("media", "reboot")
    assert executor.calls[-1][1] == "reboot"


def test_protected_targets_stay_out_even_when_scoped(yolo):
    service, _, _, tmp_path, _ = yolo
    ib_yolo(tmp_path, "on", "--scope", "management,105", "--reason", "x")
    with pytest.raises(YoloRefused, match="protected"):
        service.exec("management", "id")


def test_off_and_expiry_stop_it(yolo):
    service, _, _, tmp_path, _ = yolo
    ib_yolo(tmp_path, "on", "--scope", "media", "--reason", "x")
    assert ib_yolo(tmp_path, "off").returncode == 0
    assert service.state()["active"] is False
    ib_yolo(tmp_path, "on", "--scope", "media", "--reason", "x", "--ttl", "1m")
    service._clock = lambda: __import__("time").time() + 120
    assert service.state()["active"] is False


def test_the_cli_refuses_more_than_two_hours_and_a_hand_edited_long_state(yolo):
    service, _, _, tmp_path, _ = yolo
    assert ib_yolo(tmp_path, "on", "--scope", "media", "--reason", "x", "--ttl", "3h").returncode != 0
    assert ib_yolo(tmp_path, "on", "--scope", "media").returncode != 0  # a reason is required
    state_file = tmp_path / "state" / "state.json"
    state_file.parent.mkdir(parents=True, exist_ok=True)
    now = __import__("time").time()
    state_file.write_text(json.dumps({"active": True, "id": "abcdef12", "scope": ["media"], "reason": "x", "started_at": now, "expires_at": now + 10 * 3600}))
    assert service.state()["active"] is False


def test_no_endpoint_switches_it_on_and_status_shows_it(tmp_path):
    vault = tmp_path / "vault"
    (vault / "documentacion").mkdir(parents=True)
    settings = Settings(api_key=KEY, vault_dir=vault, yolo_state_file=tmp_path / "state" / "state.json", yolo_log_file=tmp_path / "log" / "yolo.log")
    client = TestClient(create_app(settings))
    for method, path in (("post", "/yolo"), ("put", "/yolo"), ("post", "/yolo/on"), ("delete", "/yolo")):
        assert getattr(client, method)(path, headers=AUTH).status_code in (404, 405)
    assert client.get("/yolo", headers=AUTH).json() == {"active": False}
    assert client.post("/yolo/exec", json={"target": "media", "command": "id"}, headers=AUTH).status_code == 403
    assert client.get("/status", headers=AUTH).json()["yolo"] == {"active": False}


def test_without_a_state_file_yolo_does_not_exist(tmp_path):
    client = TestClient(create_app(Settings(api_key=KEY, vault_dir=tmp_path)))
    assert client.post("/yolo/exec", json={"target": "media", "command": "id"}, headers=AUTH).status_code == 503


def test_a_state_that_starts_in_the_future_is_ignored(yolo):
    service, _, _, tmp_path, _ = yolo
    now = __import__("time").time()
    state_file = tmp_path / "state" / "state.json"
    state_file.parent.mkdir(parents=True, exist_ok=True)
    start = now + 30 * 86400
    state_file.write_text(json.dumps({"active": True, "id": "abcdef12", "scope": ["media"], "reason": "x", "started_at": start, "expires_at": start + 3600}))
    assert service.state()["active"] is False
