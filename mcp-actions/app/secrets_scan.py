"""Heuristic check for secret values in note content.

It decides only whether a write may skip the user's prompt (the token prefix): a hit
never blocks a write, it makes Claude Code ask. References such as {{ secret_x }},
<placeholder> or [REDACTED] are not values and do not count.
"""

import re

_PATTERNS = [
    ("private key", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
    ("assignment", re.compile(
        r"(?i)\b(pass(word|wd)?|secret|token|api[_-]?key|access[_-]?key|client[_-]?secret|auth[_-]?key)\b"
        r"\s*[:=]\s*[\"']?(?P<value>[^\s\"'`|,;]{6,})"
    )),
    ("credential in URL", re.compile(r"[a-z][a-z0-9+.-]*://[^\s/:@]+:(?P<value>[^\s/@]{3,})@")),
    ("known token format", re.compile(
        r"\b(gh[pousr]_[A-Za-z0-9]{20,}|sk-[A-Za-z0-9_-]{20,}|tskey-[A-Za-z0-9-]{10,}|AKIA[0-9A-Z]{16}|"
        r"xox[abpr]-[A-Za-z0-9-]{10,}|eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,})"
    )),
]  # fmt: skip
_NOT_A_VALUE = re.compile(r"^(\{\{.*|<.*>|\[?REDACTED\]?|\$\{?[A-Za-z_].*|\*+|x+|\.\.\.|secret_[a-z0-9_]+.*)$", re.IGNORECASE)


def secret_findings(text: str) -> list[str]:
    """Kinds of secret-looking values found, without the values themselves."""
    found = []
    for kind, pattern in _PATTERNS:
        for match in pattern.finditer(text):
            value = match.groupdict().get("value")
            if value is not None and _NOT_A_VALUE.match(value):
                continue
            found.append(kind)
            break
    return found
