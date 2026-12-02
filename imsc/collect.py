from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from .config import AppConfig
from .contacts import ContactAliases, load_contact_aliases
from .report import ActivityItem, format_activity_date
from .schedule import WeeklyWindow
from .store import EventStore
from .utils import phone_digits
from .waha import WahaClient, WahaError, WahaMessage

TITLE_PATTERN = re.compile(r"\*([^*]+)\*")
WEEKLY_PATTERN = re.compile(r"\bweekly\b", re.IGNORECASE)


class CollectionError(RuntimeError):
    pass


@dataclass(frozen=True)
class Marker:
    marker_timestamp_ms: int
    following: WahaMessage
    recovered_after_revoked: bool


@dataclass(frozen=True)
class CollectionResult:
    items: tuple[ActivityItem, ...]
    warnings: tuple[str, ...]
    notices: tuple[str, ...] = ()


@dataclass(frozen=True)
class Identity:
    display: str | None
    phone: str | None


def _normalized_text(message: WahaMessage) -> str:
    return " ".join(message.body.split())


def is_weekly_title(message: WahaMessage) -> bool:
    match = TITLE_PATTERN.search(_normalized_text(message))
    return bool(match and WEEKLY_PATTERN.search(match.group(1)))


def discover_markers(
    messages: list[WahaMessage] | tuple[WahaMessage, ...],
    start_ms: int,
    end_ms: int,
) -> list[Marker]:
    ordered = sorted(
        (message for message in messages if message.timestamp_ms is not None and message.id),
        key=lambda message: (message.timestamp_ms or 0, message.id or ""),
    )
    markers: list[Marker] = []
    for index, marker in enumerate(ordered):
        if not is_weekly_title(marker):
            continue
        following = ordered[index + 1] if index + 1 < len(ordered) else None
        # If the next post is already the following week's title, this week had
        # no engagement post; the title belongs to the next week.
        if following is not None and is_weekly_title(following):
            continue
        recovered = False
        if following is not None and following.is_revoked:
            marker_date = marker.date
            for candidate in ordered[index + 2 :]:
                if candidate.date != marker_date or is_weekly_title(candidate):
                    break
                if not candidate.is_revoked:
                    following = candidate
                    recovered = True
                    break
        if following is None or following.timestamp_ms is None:
            continue
        if not (start_ms <= following.timestamp_ms < end_ms):
            continue
        markers.append(
            Marker(
                marker_timestamp_ms=marker.timestamp_ms or 0,
                following=following,
                recovered_after_revoked=recovered,
            )
        )
    return markers


def _key_value(key: Any, *names: str) -> str | None:
    if not isinstance(key, dict):
        return None
    for name in names:
        value = key.get(name)
        if isinstance(value, str) and value:
            return value
    return None


def poll_update_voters(updates: tuple[dict[str, Any], ...], me_id: str | None) -> set[str]:
    voters: set[str] = set()
    for update in updates:
        key = update.get("pollUpdateMessageKey") or update.get("key") or update
        if isinstance(key, dict) and key.get("fromMe") is True:
            if me_id:
                voters.add(me_id)
            continue
        voter = _key_value(
            key,
            "participant",
            "participantAlt",
            "remoteJID",
            "remoteJid",
            "remoteJidAlt",
        ) or _key_value(update, "participant", "from", "sender")
        if voter:
            voters.add(voter)
    return voters


def reaction_sender(reaction: dict[str, Any], me_id: str | None) -> str | None:
    key = reaction.get("key")
    if isinstance(key, dict) and key.get("fromMe") is True:
        return me_id
    return _key_value(
        key,
        "participant",
        "participantAlt",
        "remoteJID",
        "remoteJid",
        "remoteJidAlt",
    ) or _key_value(reaction, "senderId", "sender", "participant", "participantAlt", "from")


def _strip_device(jid: str) -> str:
    user, separator, server = jid.partition("@")
    if not separator:
        return jid
    return f"{user.split(':')[0]}@{server}"


def _identity_from_contact(
    contact: dict[str, Any] | None,
    pn: str | None,
    username: str | None = None,
    *,
    allow_contact_username: bool = True,
) -> Identity:
    contact = contact or {}
    if username is None and allow_contact_username:
        username = contact.get("username")
    number = contact.get("number") or contact.get("phoneNumber") or contact.get("phone") or pn
    identifier = contact.get("id")
    if (
        number is None
        and isinstance(identifier, str)
        and (identifier.endswith("@c.us") or identifier.endswith("@s.whatsapp.net"))
    ):
        number = identifier
    name = (
        contact.get("pushname")
        or contact.get("pushName")
        or contact.get("name")
        or contact.get("shortName")
        or contact.get("fullName")
    )
    phone = phone_digits(str(number)) if number is not None else None
    if username is not None:
        cleaned = str(username).strip().lstrip("@")
        if cleaned:
            return Identity(display=f"@{cleaned}", phone=phone)
    if phone:
        return Identity(display=f"+{phone}", phone=phone)
    if name is not None:
        cleaned = " ".join(str(name).split())
        if cleaned:
            return Identity(display=cleaned, phone=None)
    return Identity(display=None, phone=phone)


def _phone_jid(value: str | None) -> str | None:
    if not value:
        return None
    return value.replace("@s.whatsapp.net", "@c.us")


def resolve_identity(
    waha: WahaClient,
    sender_id: str | None,
    me_id: str | None,
    cache: dict[str, Identity],
    group_phones: dict[str, str],
    aliases: ContactAliases | None = None,
    live_usernames: dict[str, str] | None = None,
) -> Identity | None:
    if not sender_id:
        return None
    if sender_id == me_id and me_id is not None:
        jid = me_id
    else:
        jid = _strip_device(sender_id)
    if jid.endswith("@s.whatsapp.net"):
        jid = jid.replace("@s.whatsapp.net", "@c.us")
    cached = cache.get(jid)
    if cached is not None:
        return cached

    aliases = aliases or ContactAliases()
    live_usernames = live_usernames or {}
    lid_alias = aliases.for_lid(jid)
    phone_alias = aliases.for_phone(jid if jid.endswith("@c.us") else None)

    pn = _phone_jid(group_phones.get(jid)) or lid_alias.phone or phone_alias.phone
    if pn is None and jid.endswith("@c.us"):
        pn = jid
    if pn is None and jid.endswith("@lid"):
        try:
            pn = _phone_jid(waha.phone_for_lid(jid))
        except WahaError:
            pn = None

    live_present = jid in live_usernames
    if live_present:
        username = live_usernames[jid] or None
    else:
        username = lid_alias.username
        if username is None and pn:
            username = aliases.for_phone(pn).username
        if username is None and jid.endswith("@c.us"):
            username = phone_alias.username

    try:
        contact = waha.contact(jid)
    except WahaError:
        contact = None
    if pn:
        try:
            pn_contact = waha.contact(pn)
        except WahaError:
            pn_contact = None
        if pn_contact:
            merged = dict(pn_contact)
            if contact:
                merged.update({key: value for key, value in contact.items() if value})
            contact = merged
    identity = _identity_from_contact(
        contact,
        pn,
        username,
        allow_contact_username=not live_present,
    )
    cache[jid] = identity
    return identity


def resolve_displays(
    waha: WahaClient,
    sender_ids: list[str],
    me_id: str | None,
    cache: dict[str, Identity],
    group_phones: dict[str, str],
    ignored_phone_numbers: tuple[str, ...],
    aliases: ContactAliases | None = None,
    live_usernames: dict[str, str] | None = None,
) -> tuple[list[str], int]:
    ignored = set(ignored_phone_numbers)
    displays: dict[str, None] = {}
    unresolved = 0
    for sender_id in dict.fromkeys(sender_ids):
        identity = resolve_identity(
            waha, sender_id, me_id, cache, group_phones, aliases, live_usernames
        )
        if identity is None:
            unresolved += 1
            continue
        if identity.phone and identity.phone in ignored:
            continue
        if identity.display is None:
            unresolved += 1
            continue
        displays.setdefault(identity.display, None)
    return sorted(displays, key=str.casefold), unresolved


def _iso(timestamp_ms: int) -> str:
    return datetime.fromtimestamp(timestamp_ms / 1000, tz=UTC).isoformat().replace("+00:00", "Z")


def collect_engagement(
    waha: WahaClient,
    config: AppConfig,
    store: EventStore,
    window: WeeklyWindow,
    me_id: str | None,
    *,
    strict: bool = True,
    aliases: ContactAliases | None = None,
) -> CollectionResult:
    chat_id = config.selected_chat.id
    warnings: list[str] = []
    try:
        group_phones = waha.group_phone_map(chat_id)
    except WahaError:
        group_phones = {}
    aliases = aliases if aliases is not None else load_contact_aliases()
    live_usernames = store.usernames() if hasattr(store, "usernames") else {}

    before = waha.messages_before(chat_id, window.start_ms)
    if not before:
        message = (
            f"WhatsApp's stored history for {chat_id} has no message before "
            f"the report start {_iso(window.start_ms)}; refusing to send an "
            "incomplete report. Wait for WAHA to finish syncing and retry."
        )
        if strict:
            raise CollectionError(message)
        warnings.append("History starts after the report window; the report may be incomplete.")

    messages = waha.messages(chat_id, window.start_ms, window.end_ms)
    markers = discover_markers(messages, window.start_ms, window.end_ms)
    items: list[ActivityItem] = []
    identity_cache: dict[str, Identity] = {}
    unresolved_total = 0
    revoked_replacement = False

    for marker in markers:
        following = marker.following
        timestamp_ms = following.timestamp_ms
        if timestamp_ms is None:
            continue
        item_date = format_activity_date(timestamp_ms)
        if following.is_poll:
            poll_id = following.id
            votes = store.poll_voters(poll_id) if poll_id else []
            updates = following.poll_updates
            raw_voters = (
                {vote.voter_id for vote in store.raw_poll_voters(poll_id)} if poll_id else set()
            )
            live_voters = {vote.voter_id for vote in votes} | raw_voters
            stored_voters = poll_update_voters(updates, me_id)
            captured = list(dict.fromkeys([*live_voters, *stored_voters]))
            if updates and not captured:
                message = (
                    f"{item_date}: the poll has {len(updates)} encrypted vote "
                    "record(s) but no recoverable voter identities; refusing to "
                    "send an incomplete report."
                )
                if strict:
                    raise CollectionError(message)
                warnings.append(message)
                continue
            if not captured and following.source_web_msg is None:
                message = (
                    f"{item_date}: poll voter data is unavailable (no live votes "
                    "and no stored poll updates); refusing to send an incomplete "
                    "report."
                )
                if strict:
                    raise CollectionError(message)
                warnings.append(message)
            missing_from_ingester = stored_voters - live_voters
            if missing_from_ingester:
                warnings.append(
                    f"{item_date}: {len(missing_from_ingester)} poll voters were "
                    "recovered from WhatsApp history because no live poll events "
                    "were recorded."
                )
            activity = 2
            kind = "poll"
        else:
            captured = []
            for reaction in following.reactions:
                sender = reaction_sender(reaction, me_id)
                if sender:
                    captured.append(sender)
            if following.id:
                captured.extend(
                    sender.reactor_id for sender in store.reaction_senders(following.id)
                )
            activity = 1
            kind = "reaction"

        displays, unresolved = resolve_displays(
            waha,
            captured,
            me_id,
            identity_cache,
            group_phones,
            config.ignored_phone_numbers,
            aliases,
            live_usernames,
        )
        items.append(
            ActivityItem(
                timestamp_ms=timestamp_ms,
                activity=activity,
                participant_displays=tuple(displays),
            )
        )
        if unresolved:
            noun = "poll voters" if kind == "poll" else "reaction senders"
            warnings.append(
                f"{item_date}: {unresolved} {noun} could not be matched to a "
                "contact and were omitted."
            )
        if marker.recovered_after_revoked:
            warnings.append(
                f"{item_date}: the weekly post was revoked; the next same-day post was used."
            )
        unresolved_total += unresolved
        revoked_replacement = revoked_replacement or marker.recovered_after_revoked

    notices: list[str] = []
    if unresolved_total:
        noun = "participant" if unresolved_total == 1 else "participants"
        notices.append(f"{unresolved_total} {noun} could not be identified and are omitted.")
    if revoked_replacement:
        notices.append("A weekly post was replaced after deletion.")

    return CollectionResult(items=tuple(items), warnings=tuple(warnings), notices=tuple(notices))
