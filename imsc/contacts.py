from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .config import data_directory


def _normalize_phone(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    cleaned = value.strip().replace("@s.whatsapp.net", "@c.us")
    if not cleaned.endswith("@c.us"):
        return None
    number = cleaned[: -len("@c.us")]
    if not number.isdigit():
        return None
    return cleaned


def _normalize_lid(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    cleaned = value.strip()
    if not cleaned.endswith("@lid"):
        return None
    number = cleaned[: -len("@lid")]
    return cleaned if number.isdigit() else None


def _normalize_username(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    cleaned = value.strip().lstrip("@")
    return cleaned or None


@dataclass(frozen=True)
class ContactAlias:
    username: str | None = None
    phone: str | None = None


@dataclass(frozen=True)
class ContactAliases:
    by_lid: dict[str, ContactAlias] = field(default_factory=dict)
    by_phone: dict[str, ContactAlias] = field(default_factory=dict)

    def for_lid(self, lid: str) -> ContactAlias:
        return self.by_lid.get(lid, ContactAlias())

    def for_phone(self, phone: str | None) -> ContactAlias:
        return self.by_phone.get(phone, ContactAlias()) if phone else ContactAlias()


def _parse_alias(value: object) -> ContactAlias | None:
    if not isinstance(value, dict):
        return None
    username = _normalize_username(value.get("username"))
    phone = _normalize_phone(value.get("phone"))
    if username is None and phone is None:
        return None
    return ContactAlias(username=username, phone=phone)


def load_contact_aliases(path: Path | None = None) -> ContactAliases:
    """Load the exported WhatsApp contact aliases if the file exists.

    The file is an operator-maintained cache; a missing or malformed file must
    never stop a report. In that case identities fall back to the group
    participant list and WAHA's contact API.
    """
    target = path or (data_directory() / "contact-usernames.json")
    try:
        raw: Any = json.loads(target.read_text(encoding="utf-8"))
    except (FileNotFoundError, OSError, json.JSONDecodeError):
        return ContactAliases()
    if not isinstance(raw, dict):
        return ContactAliases()

    by_lid: dict[str, ContactAlias] = {}
    by_phone: dict[str, ContactAlias] = {}
    for key, value in raw.items():
        if key not in {"by_lid", "by_phone"} or not isinstance(value, dict):
            continue
        for identifier, item in value.items():
            alias = _parse_alias(item)
            if alias is None:
                continue
            if key == "by_lid":
                lid = _normalize_lid(identifier)
                if lid is not None:
                    by_lid[lid] = alias
            else:
                phone = _normalize_phone(identifier)
                if phone is not None:
                    by_phone[phone] = alias

    return ContactAliases(by_lid=by_lid, by_phone=by_phone)
