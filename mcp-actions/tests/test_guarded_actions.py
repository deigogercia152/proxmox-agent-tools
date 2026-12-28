"""Guarded Proxmox actions: preview_<action> (runner dry run + token), then <action>(same args, token)."""

import json

import pytest

from conftest import RUNNER_KEY

LXC = ("POST", "/proxmox/lxc")
LXC_ARGS = {"hostname": "x", "template": "t", "storage": "s", "bridge": "b"}
POWER = ("POST", "/proxmox/guests/1000/power")


def executed(h, path):
    """Bodies the runner received for a real (non dry run) call."""
    return [b for b in h.runner.bodies(*path) if b and b.get("dry_run") is False]


def previewed(h, tool, args, path, plan):
    h.runner.responses[path] = (200, {"plan": plan})
    result = h.call(f"preview_{tool}", **args)
    assert result["ok"] is True
    return result


def test_preview_returns_the_runner_plan_and_a_token_and_executes_nothing(h):
    result = previewed(h, "create_lxc", LXC_ARGS, LXC, {"vmid": 1002, "hostname": "x"})
    assert result["plan"] == {"vmid": 1002, "hostname": "x"}
    assert result["token"]
    assert [b["dry_run"] for b in h.runner.bodies(*LXC)] == [True]


def test_execute_with_a_valid_token_runs_the_previewed_request(h):
    token = previewed(h, "power_guest", {"vmid": 1000, "action": "reboot"}, POWER, {"vmid": 1000, "name": "dns"})["token"]
    h.runner.responses[POWER] = (200, {"plan": {"vmid": 1000, "name": "dns"}, "result": "done"})
    result = h.call("power_guest", vmid=1000, action="reboot", token=token)
    assert result["ok"] is True
    (body,) = executed(h, POWER)
    assert body["action"] == "reboot" and "vmid" not in body  # guest actions keep the VMID in the path


def test_runner_policy_error_on_preview_issues_no_token(h):
    h.runner.responses[LXC] = (422, {"detail": "bridge must be one of ['vmbr1']"})
    result = h.call("preview_create_lxc", **LXC_ARGS)
    assert result["ok"] is False and "token" not in result
    assert "vmbr1" in json.dumps(result)


@pytest.mark.parametrize("token", ["", "not-a-token"])
def test_missing_or_unknown_token_is_refused_and_never_executes(h, token):
    previewed(h, "create_lxc", LXC_ARGS, LXC, {"vmid": 1002})
    result = h.call("create_lxc", **LXC_ARGS, token=token)
    assert result["ok"] is False and result["error"]
    assert executed(h, LXC) == []


def test_expired_token_is_refused(h):
    token = previewed(h, "create_lxc", LXC_ARGS, LXC, {"vmid": 1002})["token"]
    h.clock.now += 15 * 60 + 1
    result = h.call("create_lxc", **LXC_ARGS, token=token)
    assert result["ok"] is False
    assert executed(h, LXC) == []


def test_token_still_valid_just_before_expiry(h):
    token = previewed(h, "create_lxc", LXC_ARGS, LXC, {"vmid": 1002})["token"]
    h.clock.now += 15 * 60 - 1
    assert h.call("create_lxc", **LXC_ARGS, token=token)["ok"] is True


def test_token_is_single_use(h):
    token = previewed(h, "create_lxc", LXC_ARGS, LXC, {"vmid": 1002})["token"]
    assert h.call("create_lxc", **LXC_ARGS, token=token)["ok"] is True
    again = h.call("create_lxc", **LXC_ARGS, token=token)
    assert again["ok"] is False
    assert len(executed(h, LXC)) == 1


def test_token_for_other_arguments_is_refused(h):
    token = previewed(h, "create_lxc", LXC_ARGS, LXC, {"vmid": 1002})["token"]
    result = h.call("create_lxc", **{**LXC_ARGS, "cores": 8}, token=token)
    assert result["ok"] is False
    assert executed(h, LXC) == []


def test_token_of_another_action_is_refused(h):
    token = previewed(h, "power_guest", {"vmid": 1000, "action": "start"}, POWER, {"vmid": 1000})["token"]
    result = h.call("power_guest", vmid=1000, action="stop", token=token)
    assert result["ok"] is False
    assert executed(h, POWER) == []


def test_plan_changed_since_the_preview_is_refused(h):
    token = previewed(h, "create_lxc", LXC_ARGS, LXC, {"vmid": 1002, "hostname": "x"})["token"]
    h.runner.responses[LXC] = (200, {"plan": {"vmid": 1003, "hostname": "x"}})  # someone took 1002
    result = h.call("create_lxc", **LXC_ARGS, token=token)
    assert result["ok"] is False
    assert executed(h, LXC) == []


def test_create_pins_the_previewed_vmid(h):
    token = previewed(h, "create_lxc", LXC_ARGS, LXC, {"vmid": 1002, "hostname": "x"})["token"]
    h.call("create_lxc", **LXC_ARGS, token=token)
    dry = h.runner.bodies(*LXC)[0]
    (execute,) = executed(h, LXC)
    assert "vmid" not in dry
    assert execute == {**dry, "vmid": 1002, "dry_run": False}


def test_create_vm_from_iso_sends_no_template_fields(h):
    path = ("POST", "/proxmox/vm")
    args = {"name": "win", "iso": "local:iso/win.iso", "storage": "local-lvm", "bridge": "vmbr1"}
    token = previewed(h, "create_vm", args, path, {"vmid": 1002, "name": "win"})["token"]
    h.call("create_vm", **args, token=token)
    dry = h.runner.bodies(*path)[0]
    assert not {"template", "ip", "gateway"} & dry.keys()
    assert executed(h, path)[0]["vmid"] == 1002


def test_create_vm_from_template_sends_the_template_fields(h):
    path = ("POST", "/proxmox/vm")
    args = {"name": "vault", "storage": "local-lvm", "bridge": "vmbr1", "template": 9000, "ip": "192.168.20.30/24", "gateway": "192.168.20.1"}
    token = previewed(h, "create_vm", args, path, {"vmid": 1002, "name": "vault"})["token"]
    h.call("create_vm", **args, token=token)
    dry = h.runner.bodies(*path)[0]
    assert dry["template"] == 9000 and dry["iso"] is None and dry["ip"] == "192.168.20.30/24"
    assert executed(h, path)[0]["vmid"] == 1002


def test_set_guest_options_sends_only_what_changes(h):
    path = ("POST", "/proxmox/guests/1003/options")
    args = {"vmid": 1003, "onboot": True, "delete_nic": "net1"}
    token = previewed(h, "set_guest_options", args, path, {"vmid": 1003, "changes": {"onboot": [0, 1]}})["token"]
    h.call("set_guest_options", **args, token=token)
    assert h.runner.bodies(*path)[0] == {"onboot": True, "delete_nic": "net1", "dry_run": True}
    assert executed(h, path) == [{"onboot": True, "delete_nic": "net1", "dry_run": False}]


def test_enroll_guest_splits_groups_and_executes_the_previewed_request(h):
    path = ("POST", "/enroll")
    args = {"name": "vault", "vmid": 1000, "address": "10.0.0.21", "groups": "vms, docker"}
    plan = {"target": "vault", "vmid": 1000, "fingerprint": "SHA256:abc"}
    result = previewed(h, "enroll_guest", args, path, plan)
    assert "SHA256:abc" in json.dumps(result)
    h.call("enroll_guest", **args, token=result["token"])
    dry = h.runner.bodies(*path)[0]
    assert dry["groups"] == ["vms", "docker"]
    assert executed(h, path) == [{**dry, "dry_run": False}]


def test_runner_key_goes_to_the_runner_and_never_to_the_model(h):
    token = previewed(h, "create_lxc", LXC_ARGS, LXC, {"vmid": 1002})["token"]
    result = h.call("create_lxc", **LXC_ARGS, token=token)
    assert set(h.runner.auth) == {f"Bearer {RUNNER_KEY}"}
    assert RUNNER_KEY not in json.dumps(result)
    for tool in h.tool_names():
        assert RUNNER_KEY not in json.dumps(tool.model_dump(mode="json"))


def test_get_proxmox_policy_is_a_plain_read(h):
    h.runner.responses[("GET", "/proxmox/policy")] = (200, {"pool": "ai"})
    assert h.call("get_proxmox_policy") == {"ok": True, "pool": "ai"}
    assert h.runner.requests() == [("GET", "/proxmox/policy")]


def test_runner_unreachable_is_reported_as_not_ok(h):
    def boom(method, path, body):
        import httpx

        raise httpx.ConnectError("refused")

    h.runner.hook = boom
    result = h.call("get_proxmox_policy")
    assert result["ok"] is False


def test_tools_are_split_into_previews_and_executing_actions(h):
    names = {t.name for t in h.tool_names()}
    for action in ("create_lxc", "create_vm", "set_guest_options", "enroll_guest", "power_guest", "restart_container"):
        assert {action, f"preview_{action}"} <= names
    assert {"preview_doc_note", "create_doc_note", "update_doc_note"} <= names
    assert {"get_proxmox_policy", "propose_plan", "get_plan", "apply_plan", "preview_rollback_plan", "rollback_plan"} <= names


def test_create_lxc_sends_the_extras_only_when_given(h):
    h.runner.responses[("POST", "/proxmox/lxc")] = (200, {"plan": {"vmid": 1002}})
    base = {"hostname": "guest-nw", "template": "t", "storage": "local-lvm", "bridge": "vmbr1"}
    h.call("preview_create_lxc", **base)
    h.call("preview_create_lxc", **base, extra_nets=[{"bridge": "vmbr2"}], features=["nesting"],
           devices=[{"path": "/dev/net/tun"}], timezone="Europe/Madrid", onboot=True)  # fmt: skip
    plain, extended = h.runner.bodies("POST", "/proxmox/lxc")
    assert not {"extra_nets", "features", "devices", "timezone", "onboot", "nameservers", "mounts"} & set(plain)
    assert extended["features"] == ["nesting"] and extended["devices"] == [{"path": "/dev/net/tun"}]
    assert extended["timezone"] == "Europe/Madrid" and extended["onboot"] is True


RESTART = ("POST", "/containers/restart")
RESTART_PLAN = {"target": "media", "container": "onepacerr", "compose_project": "onepacerr", "action": "restart", "snapshot": None}


def test_restart_container_previews_then_restarts_exactly_what_was_previewed(h):
    token = previewed(h, "restart_container", {"target": "media", "container": "onepacerr"}, RESTART, RESTART_PLAN)["token"]
    assert executed(h, RESTART) == []
    h.runner.responses[RESTART] = (200, {"plan": RESTART_PLAN, "exit_code": 0})
    result = h.call("restart_container", target="media", container="onepacerr", token=token)
    assert result["ok"] is True
    assert executed(h, RESTART) == [{"target": "media", "container": "onepacerr", "dry_run": False}]


def test_restart_container_token_is_bound_to_its_container(h):
    token = previewed(h, "restart_container", {"target": "media", "container": "onepacerr"}, RESTART, RESTART_PLAN)["token"]
    result = h.call("restart_container", target="media", container="qbittorrent", token=token)
    assert result["ok"] is False
    assert executed(h, RESTART) == []
