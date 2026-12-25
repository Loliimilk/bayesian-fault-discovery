"""Provision file-backed Compose secrets once, without printing their values."""
import json
import os
from pathlib import Path
import re
import secrets


ROOT = Path(__file__).resolve().parents[1]
REGISTRY = json.loads((ROOT / "contracts/targets.json").read_text(encoding="utf-8"))


def database_hosts(registry):
    hosts = {}
    for target in registry["targets"]:
        if target["role"] != "postgresql":
            continue
        owner = target["owner"]
        if not re.fullmatch("[a-z]+", owner) or owner in hosts or target["name"] != owner + "-db":
            raise ValueError("Invalid database target")
        hosts[owner] = target["name"]
    if set(hosts) != {"catalog", "inventory", "pricing", "order", "payment"}:
        raise ValueError("Unexpected database owners")
    return hosts


DATABASES = database_hosts(REGISTRY)
FILES = tuple(f"{owner}_{role}" for owner in DATABASES for role in ("admin", "app"))


def provision(directory):
    """Keep an existing set intact, even when it is incomplete or invalid."""
    if directory.is_symlink():
        raise ValueError("Refusing a linked secret directory")
    created = not directory.exists()
    if created:
        directory.mkdir(mode=0o700)
    if not directory.is_dir() or (os.name == "posix" and directory.stat().st_mode & 0o077):
        raise ValueError("Use a private directory with owner-only access")

    if created:
        for name in FILES:
            path = directory / name
            with path.open("x", encoding="ascii", newline="\n") as stream:
                stream.write(secrets.token_urlsafe(32) + "\n")
            # The container UID must be able to read an individual bind mount.
            # Access on the host is restricted by the enclosing directory.
            if os.name == "posix":
                path.chmod(0o444)

    values = set()
    for name in FILES:
        path = directory / name
        if path.is_symlink() or not path.is_file():
            raise ValueError("Incomplete secret set. Restore the original files for these volumes.")
        raw = path.read_bytes()
        if not re.fullmatch(rb"[A-Za-z0-9_-]{43}\n", raw) or raw in values:
            raise ValueError("Invalid or duplicated secret. Existing files were left untouched.")
        values.add(raw)
    return created


if __name__ == "__main__":
    try:
        created = provision(ROOT / "secrets")
    except (OSError, ValueError) as exc:
        raise SystemExit(f"Cannot prepare database settings. {exc}") from None
    print("Created private database settings." if created else "Existing settings verified and preserved.")
