#!/usr/bin/env python3
"""Export WhatsApp usernames from an old whatsapp-web.js Chromium profile.

WAHA's GOWS engine does not expose contact usernames, so the legacy profile is
used once to build ``data/contact-usernames.json``. Reports prefer those
usernames and fall back to phone numbers. Run this before deleting
``data/auth``:

    pip install cramjam
    python scripts/import_legacy_usernames.py

The default profile is the old ``imsc-scraper`` LocalAuth directory. If the
GOWS database exists, username changes newer than the profile are overlaid.
The output is read by ``imsc.contacts.load_contact_aliases``.
"""

from __future__ import annotations

import argparse
import json
import re
import sqlite3
import struct
import sys
from pathlib import Path

MAGIC = 0xDB4775248B80FB57
JID = re.compile(r"^\d{5,}@(?:lid|c\.us|s\.whatsapp\.net)$")
DEFAULT_PROFILE = (
    Path("data/auth/session-imsc-scraper/Default/IndexedDB")
    / "https_web.whatsapp.com_0.indexeddb.leveldb"
)
DEFAULT_OUTPUT = Path("data/contact-usernames.json")


def _varint(buf: bytes, pos: int) -> tuple[int, int]:
    result = 0
    shift = 0
    while True:
        byte = buf[pos]
        pos += 1
        result |= (byte & 0x7F) << shift
        if not byte & 0x80:
            return result, pos
        shift += 7


def _block(data: bytes, offset: int, size: int) -> bytes:
    block = data[offset : offset + size]
    compression = data[offset + size]
    if compression == 0:
        return block
    if compression != 1:
        raise ValueError(f"unknown LevelDB compression {compression}")
    try:
        import cramjam  # type: ignore
    except ImportError:
        try:
            import snappy  # type: ignore
        except ImportError as error:
            raise RuntimeError("install cramjam (or python-snappy) to read .ldb files") from error
        return snappy.decompress(block)
    return bytes(cramjam.snappy.decompress_raw(block))


def _entries(block: bytes):
    restarts = struct.unpack_from("<I", block, len(block) - 4)[0]
    end = len(block) - 4 - 4 * restarts
    pos = 0
    key = b""
    while pos < end:
        shared, pos = _varint(block, pos)
        non_shared, pos = _varint(block, pos)
        value_len, pos = _varint(block, pos)
        key = key[:shared] + block[pos : pos + non_shared]
        pos += non_shared
        value = block[pos : pos + value_len]
        pos += value_len
        yield key, value


def _table(path: Path):
    data = path.read_bytes()
    footer = data[-48:]
    if struct.unpack_from("<Q", footer, 40)[0] != MAGIC:
        raise ValueError("not a LevelDB table")
    pos = 0
    _meta_offset, pos = _varint(footer, pos)
    _meta_size, pos = _varint(footer, pos)
    index_offset, pos = _varint(footer, pos)
    index_size, pos = _varint(footer, pos)
    for _key, handle in _entries(_block(data, index_offset, index_size)):
        handle_pos = 0
        offset, handle_pos = _varint(handle, handle_pos)
        size, handle_pos = _varint(handle, handle_pos)
        yield from _entries(_block(data, offset, size))


def _strings(value: bytes) -> list[str]:
    found: list[str] = []
    current = bytearray()
    for byte in value:
        if 32 <= byte <= 126:
            current.append(byte)
        else:
            if len(current) >= 2:
                found.append(current.decode("ascii"))
            current.clear()
    if len(current) >= 2:
        found.append(current.decode("ascii"))
    return found


def _clean(value: str) -> str:
    return value.rstrip("\"'`_ ").strip()


def _fields(strings: list[str]) -> dict[str, str]:
    names = {"id", "username", "phoneNumber"}
    result: dict[str, str] = {}
    for index, raw in enumerate(strings):
        name = _clean(raw)
        if name not in names or index + 1 >= len(strings) or name in result:
            continue
        value = _clean(strings[index + 1])
        if value.startswith("usernameSoftDeleted"):
            continue
        if value:
            result[name] = value
    return result


def _phone(value: str | None) -> str | None:
    if not value:
        return None
    value = value.replace("@s.whatsapp.net", "@c.us")
    return value if JID.match(value) and value.endswith("@c.us") else None


def export(profile: Path) -> dict[str, dict[str, dict[str, str]]]:
    by_lid: dict[str, dict[str, str]] = {}
    by_phone: dict[str, dict[str, str]] = {}
    skipped: list[str] = []
    for path in sorted(profile.glob("*.ldb")):
        try:
            rows = list(_table(path))
        except Exception as error:  # noqa: BLE001
            skipped.append(f"{path.name}: {error}")
            continue
        for _key, value in rows:
            strings = _strings(value)
            if not any(_clean(item) == "username" for item in strings):
                continue
            data = _fields(strings)
            identifier = data.get("id")
            username = _clean(data.get("username", "")).lstrip("@")
            if not identifier or not username:
                continue
            phone = _phone(data.get("phoneNumber"))
            if not phone and identifier.endswith(("@c.us", "@s.whatsapp.net")):
                phone = _phone(identifier)
            entry: dict[str, str] = {"username": username}
            if phone:
                entry["phone"] = phone
            if identifier.endswith("@lid"):
                by_lid[identifier] = entry
            if phone:
                by_phone[phone] = entry
    for item in skipped:
        print(f"skipped {item}", file=sys.stderr)
    return {"by_lid": by_lid, "by_phone": by_phone}


def apply_waha_changes(payload: dict, database: Path, newer_than: float) -> int:
    """Overlay username changes made after the Chromium profile was written."""
    connection = sqlite3.connect(database)
    latest: dict[str, tuple[str, int]] = {}
    for (raw,) in connection.execute(
        "SELECT data FROM gows_messages WHERE cast(data AS text) LIKE '%CHANGE_USERNAME%'"
    ):
        try:
            message = json.loads(raw)
        except (TypeError, json.JSONDecodeError):
            continue
        source = message.get("SourceWebMsg") or {}
        if source.get("messageStubType") != "CHANGE_USERNAME":
            continue
        parameters = source.get("messageStubParameters") or []
        if len(parameters) < 3:
            continue
        username, lid = parameters[1], parameters[2]
        timestamp = int(source.get("messageTimestamp") or 0)
        if not isinstance(username, str) or not isinstance(lid, str):
            continue
        if lid.endswith("@lid") and (lid not in latest or timestamp >= latest[lid][1]):
            latest[lid] = (username.strip().lstrip("@"), timestamp)

    changed = 0
    for lid, (username, timestamp) in latest.items():
        if timestamp <= newer_than:
            continue
        old = payload["by_lid"].get(lid) or {}
        phone = old.get("phone")
        if username:
            entry = {"username": username}
            if phone:
                entry["phone"] = phone
            payload["by_lid"][lid] = entry
            if phone:
                payload["by_phone"][phone] = entry
        else:
            payload["by_lid"].pop(lid, None)
            if phone and payload["by_phone"].get(phone, {}).get("username") == old.get("username"):
                payload["by_phone"].pop(phone, None)
        changed += 1
    return changed


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--profile", type=Path, default=DEFAULT_PROFILE)
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    parser.add_argument(
        "--waha-db",
        type=Path,
        default=Path("data/waha/gows/default/gows.db"),
        help="GOWS database used to overlay username changes newer than the profile",
    )
    arguments = parser.parse_args()
    if not arguments.profile.is_dir():
        raise SystemExit(f"profile not found: {arguments.profile}")
    tables = list(arguments.profile.glob("*.ldb"))
    if not tables:
        raise SystemExit(f"no LevelDB tables in {arguments.profile}")
    payload = export(arguments.profile)
    profile_written = max(table.stat().st_mtime for table in tables)
    if arguments.waha_db.is_file():
        changed = apply_waha_changes(payload, arguments.waha_db, profile_written)
        print(f"overlaid {changed} newer GOWS username change(s)")
    arguments.output.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    arguments.output.write_text(
        json.dumps(payload, indent=1, sort_keys=True) + "\n", encoding="utf-8"
    )
    arguments.output.chmod(0o600)
    print(
        f"wrote {len(payload['by_lid'])} LID aliases and "
        f"{len(payload['by_phone'])} phone aliases to {arguments.output}"
    )


if __name__ == "__main__":
    main()
