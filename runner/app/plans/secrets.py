"""Secrets generated and encrypted by the runner. The model only ever sees the names.

A playbook references `{{ secret_<name> }}`. The first time a name is used the runner
generates a random value, encrypts it with ansible-vault and stores the encrypted
variable in the IaC repo (iac/secrets/<name>.yml). Bundles carry the encrypted text;
the value is decrypted only inside ansible-playbook, on tasks forced to no_log.

To use a value you already have (an external API key), create the file yourself:
    ansible-vault encrypt_string --vault-password-file secrets/vault_password \\
        --name secret_<name> > iac/secrets/<name>.yml
"""

from __future__ import annotations

import re
import secrets as _random
import subprocess
from pathlib import Path

_NAME = re.compile(r"secret_([a-z0-9_]{1,64})")


class SecretError(RuntimeError):
    pass


class SecretStore:
    def __init__(self, directory: Path, vault_password_file: Path):
        self._dir = directory
        self._password = vault_password_file

    def _encrypt(self, var: str, value: str) -> str:
        proc = subprocess.run(
            ["ansible-vault", "encrypt_string", "--vault-password-file", str(self._password), "--stdin-name", var],
            input=value.encode(),
            capture_output=True,
            timeout=60,
            check=False,
        )
        if proc.returncode != 0:
            raise SecretError(f"ansible-vault failed for {var}: {proc.stderr[:300].decode('utf-8', 'replace')}")
        return proc.stdout.decode("utf-8")

    def ensure(self, refs: set[str]) -> tuple[str, list[str]]:
        """Return (vars file text for the bundle, names created now). Values never leave this method."""
        texts, created = [], []
        for var in sorted(refs):
            match = _NAME.fullmatch(var)
            if not match:
                raise SecretError(f"Invalid secret reference {var!r}; use secret_<lowercase_name>")
            path = self._dir / f"{match.group(1)}.yml"
            if not path.is_file():
                self._dir.mkdir(parents=True, exist_ok=True)
                path.write_text(self._encrypt(var, _random.token_urlsafe(32)), encoding="utf-8")
                path.chmod(0o600)
                created.append(var)
            texts.append(path.read_text(encoding="utf-8").rstrip() + "\n")
        return "".join(texts), created
