"""Best-effort secret redaction for everything that is sent back to the LLM.

It is a second fence, not the first: read_file already refuses credential files and
docker_inspect drops the environment. Redaction catches what still leaks into logs,
configs and Ansible output.
"""

import re

MASK = "[REDACTED]"

_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    # PEM blocks (private keys, certificates with keys).
    (re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----.*?-----END [A-Z0-9 ]*PRIVATE KEY-----", re.DOTALL), MASK),
    # Authorization headers and bearer tokens.
    (re.compile(r"(?i)\b(authorization|proxy-authorization)\s*:\s*\S.*"), r"\1: " + MASK),
    (re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]{8,}"), "Bearer " + MASK),
    # Cookies.
    (re.compile(r"(?i)\b(set-cookie|cookie)\s*:\s*\S.*"), r"\1: " + MASK),
    # Credentials in URLs: scheme://user:password@host
    (re.compile(r"([a-z][a-z0-9+.-]*://[^/\s:@]+):[^@\s/]+@", re.IGNORECASE), r"\1:" + MASK + "@"),
    # key=value / key: value where the key names a secret.
    (
        re.compile(
            r"(?i)\b([A-Za-z0-9_.-]*(?:passw(?:or)?d|passphrase|secret|token|api[_-]?key|access[_-]?key|"
            r"private[_-]?key|client[_-]?secret|auth[_-]?key|credentials?)[A-Za-z0-9_.-]*)"
            r"(\"?\s*[:=]\s*\"?)([^\s\"',;]+)"
        ),
        r"\1\2" + MASK,
    ),
    # JSON Web Tokens and well-known token shapes.
    (re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}"), MASK),
    (re.compile(r"\b(AKIA|ASIA)[A-Z0-9]{16}\b"), MASK),
    (re.compile(r"\b(gh[pousr]_[A-Za-z0-9]{30,}|glpat-[A-Za-z0-9_-]{20,}|xox[abprs]-[A-Za-z0-9-]{10,})\b"), MASK),
    # Proxmox API tokens: PVEAPIToken=user@realm!name=uuid
    (re.compile(r"(PVEAPIToken=[^=\s]+=)[0-9a-f-]{36}", re.IGNORECASE), r"\1" + MASK),
]


def redact(text: str) -> str:
    for pattern, replacement in _PATTERNS:
        text = pattern.sub(replacement, text)
    return text
