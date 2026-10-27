import os
from dataclasses import dataclass, field


MAX_APPLY_WAIT_SECONDS = 60


@dataclass(frozen=True)
class Settings:
    api_key: str
    runner_url: str = "http://runner:8001"
    runner_api_key: str = ""
    chat_id: str = "claude-code"
    doc_grant_hours: int = 8
    timeout_seconds: int = 60
    plan_check_timeout_seconds: int = 900
    plan_apply_timeout_seconds: int = 3600
    plan_poll_seconds: float = 5
    # apply_plan waits this long for a quick plan, then returns status applying (never near the client's 300 s).
    plan_apply_wait_seconds: float = 10
    # Host headers accepted on /mcp (DNS-rebinding protection); empty turns the check off.
    allowed_hosts: tuple[str, ...] = field(default=("localhost:*", "127.0.0.1:*", "mcp-actions:*"))


def _int(name: str, default: int) -> int:
    raw = os.environ.get(name, "").strip()
    return int(raw) if raw else default


def _float(name: str, default: float) -> float:
    raw = os.environ.get(name, "").strip()
    return float(raw) if raw else default


def load_settings() -> Settings:
    api_key = os.environ.get("MCP_ACTIONS_API_KEY", "")
    if len(api_key) < 32:
        raise RuntimeError("MCP_ACTIONS_API_KEY must be set (at least 32 characters).")
    hosts = os.environ.get("MCP_ALLOWED_HOSTS")
    return Settings(
        api_key=api_key,
        runner_url=os.environ.get("RUNNER_URL", "http://runner:8001"),
        runner_api_key=os.environ.get("RUNNER_API_KEY", ""),
        chat_id=os.environ.get("MCP_CHAT_ID", "claude-code") or "claude-code",
        doc_grant_hours=_int("DOC_GRANT_HOURS", 8),
        timeout_seconds=_int("RUNNER_TIMEOUT_SECONDS", 60),
        plan_check_timeout_seconds=_int("PLAN_CHECK_TIMEOUT_SECONDS", 900),
        plan_apply_timeout_seconds=_int("PLAN_APPLY_TIMEOUT_SECONDS", 3600),
        plan_poll_seconds=_float("PLAN_POLL_SECONDS", 5),
        plan_apply_wait_seconds=min(_float("PLAN_APPLY_WAIT_SECONDS", 10), MAX_APPLY_WAIT_SECONDS),
        **({} if hosts is None else {"allowed_hosts": tuple(h.strip() for h in hosts.split(",") if h.strip())}),
    )
