"""Passphrase file creation is operator-only; checks fail closed on malformed files."""

from __future__ import annotations

import getpass
import hashlib
import json
import re
import secrets
from pathlib import Path

from hubhost.connector.state import private_directory, private_file, write_private_json


def passphrase_hash(phrase: str, salt: bytes) -> str:
    return hashlib.scrypt(phrase.encode(), salt=salt, n=32768, r=8, p=1, maxmem=64 * 1024**2).hex()


def write_passphrase(path: Path, phrase: str, *, dry_run: bool = False) -> None:
    if len(phrase) < 16:
        raise ValueError("Use a passphrase of at least 16 characters")
    salt = secrets.token_bytes(32)
    record = {"salt": salt.hex(), "hash": passphrase_hash(phrase, salt)}
    if dry_run:
        return
    private_directory(path.parent)
    write_private_json(path, record, replace=False)


def verify_passphrase(path: Path, phrase: str) -> bool:
    salt, expected = read_passphrase(path)
    return secrets.compare_digest(passphrase_hash(phrase, salt), expected)


def read_passphrase(path: Path) -> tuple[bytes, str]:
    private_file(path)
    record = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(record, dict):
        raise ValueError("Invalid passphrase file")
    salt, expected = record.get("salt"), record.get("hash")
    if (
        not isinstance(salt, str)
        or not re.fullmatch(r"[0-9a-f]{64}", salt)
        or not isinstance(expected, str)
        or not re.fullmatch(r"[0-9a-f]{128}", expected)
    ):
        raise ValueError("Invalid passphrase file")
    return bytes.fromhex(salt), expected


def set_passphrase(path: Path, *, dry_run: bool = False) -> None:
    phrase = getpass.getpass("Connector passphrase (at least 16 characters): ")
    if phrase != getpass.getpass("Repeat passphrase: "):
        raise ValueError("Passphrases did not match")
    write_passphrase(path, phrase, dry_run=dry_run)
