"""Yolo tools pass through to the runner, which alone decides whether Yolo is on."""


def test_yolo_exec_posts_target_and_command_and_passes_a_refusal(h):
    h.runner.responses[("POST", "/yolo/exec")] = (403, {"detail": "Yolo mode is off."})
    result = h.call("yolo_exec", target="guest-nw", command="systemctl restart caddy")
    assert h.runner.bodies("POST", "/yolo/exec") == [{"target": "guest-nw", "command": "systemctl restart caddy"}]
    assert result["ok"] is False and result["status"] == 403


def test_yolo_write_and_status(h):
    h.runner.responses[("GET", "/yolo")] = (200, {"active": True, "scope": ["guest-nw"], "remaining_seconds": 600})
    assert h.call("yolo_status")["active"] is True
    h.call("yolo_write_file", target="guest-nw", path="/etc/caddy/Caddyfile", content=":8443 {}")
    assert h.runner.bodies("POST", "/yolo/write")[0]["path"] == "/etc/caddy/Caddyfile"


def test_there_is_no_tool_to_switch_yolo_on(h):
    names = {t.name for t in h.tool_names()}
    assert {"yolo_status", "yolo_exec", "yolo_write_file"} <= names
    assert not any(n.startswith("yolo") and n not in {"yolo_status", "yolo_exec", "yolo_write_file"} for n in names)
