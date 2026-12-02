from __future__ import annotations

import os
from pathlib import Path
from typing import Annotated, Any

import uvicorn
from fastapi import Body, FastAPI

from .config import events_database_path
from .store import EventStore


def _voter_id(payload: dict[str, Any], vote: dict[str, Any], me_id: str | None) -> str | None:
    if vote.get("fromMe") is True and me_id:
        return me_id
    for key in ("participant", "from", "to"):
        value = vote.get(key)
        if isinstance(value, str) and value:
            return value
    return None


def _reactor_id(payload: dict[str, Any], me_id: str | None) -> str | None:
    if payload.get("fromMe") is True and me_id:
        return me_id
    for key in ("participant", "from", "author"):
        value = payload.get(key)
        if isinstance(value, str) and value:
            return value
    data = payload.get("_data")
    if isinstance(data, dict):
        info = data.get("Info")
        if isinstance(info, dict):
            sender = info.get("Sender")
            if isinstance(sender, str) and sender:
                return sender
            if isinstance(sender, dict):
                for key in ("ID", "id"):
                    value = sender.get(key)
                    if isinstance(value, str) and value:
                        return value
    return None


def _username_change(payload: dict[str, Any]) -> tuple[str, str, object] | None:
    data = payload.get("_data")
    containers: list[Any] = [payload, data]
    if isinstance(data, dict):
        containers.extend(data.get(key) for key in ("SourceWebMsg", "Message", "message"))
    for container in containers:
        if not isinstance(container, dict):
            continue
        if container.get("messageStubType") != "CHANGE_USERNAME":
            continue
        parameters = container.get("messageStubParameters")
        if not isinstance(parameters, list) or len(parameters) < 3:
            continue
        username, lid = parameters[1], parameters[2]
        if not isinstance(username, str) or not isinstance(lid, str):
            continue
        timestamp = payload.get("timestamp") or container.get("messageTimestamp")
        return lid, username, timestamp
    return None


def _poll_update(payload: dict[str, Any]) -> dict[str, Any] | None:
    data = payload.get("_data")
    containers: list[Any] = [data]
    if isinstance(data, dict) and isinstance(data.get("SourceWebMsg"), dict):
        containers.append(data["SourceWebMsg"])
    for container in containers:
        if not isinstance(container, dict):
            continue
        message = container.get("Message") or container.get("message")
        if isinstance(message, dict):
            update = message.get("pollUpdateMessage")
            if isinstance(update, dict):
                return update
    update = payload.get("pollUpdateMessage")
    return update if isinstance(update, dict) else None


def _poll_id(update: dict[str, Any]) -> str | None:
    key = update.get("pollCreationMessageKey")
    if not isinstance(key, dict):
        return None
    for name in ("id", "ID"):
        value = key.get(name)
        if isinstance(value, str) and value:
            return value
    return None


def create_app(data_dir: Path | None = None) -> FastAPI:
    store = EventStore(data_dir / "waha-events.sqlite3" if data_dir else events_database_path())
    store.init()
    app = FastAPI(title="imsc-waha-ingest", docs_url=None, redoc_url=None)

    @app.get("/health")
    def health() -> dict[str, Any]:
        return {"status": "ok", "database": str(store.path), **store.counts()}

    @app.post("/webhook")
    def webhook(body: Annotated[dict[str, Any], Body()]) -> dict[str, bool]:
        event = body.get("event")
        payload = body.get("payload")
        me = body.get("me")
        me_id = me.get("id") if isinstance(me, dict) else None
        if not isinstance(payload, dict):
            return {"ok": True}

        if event == "poll.vote":
            vote = payload.get("vote")
            poll = payload.get("poll")
            if isinstance(vote, dict) and isinstance(poll, dict):
                poll_id = poll.get("id")
                voter = _voter_id(payload, vote, me_id)
                if isinstance(poll_id, str) and voter:
                    selected = vote.get("selectedOptions")
                    store.upsert_poll_vote(
                        poll_id,
                        voter,
                        selected if isinstance(selected, list) else [],
                        vote.get("timestamp"),
                    )
        elif event == "poll.vote.failed":
            vote = payload.get("vote")
            poll = payload.get("poll")
            if isinstance(vote, dict) and isinstance(poll, dict):
                poll_id = poll.get("id")
                voter = _voter_id(payload, vote, me_id)
                if isinstance(poll_id, str) and voter:
                    store.upsert_raw_poll_vote(poll_id, voter, vote.get("timestamp"))
        elif event == "message.reaction":
            reaction = payload.get("reaction")
            if isinstance(reaction, dict):
                message_id = reaction.get("messageId")
                reactor = _reactor_id(payload, me_id)
                if isinstance(message_id, str) and reactor:
                    emoji = reaction.get("text")
                    store.upsert_reaction(
                        message_id,
                        reactor,
                        emoji if isinstance(emoji, str) else "",
                        payload.get("timestamp"),
                    )
        elif event in ("message", "message.any"):
            change = _username_change(payload)
            if change is not None:
                store.upsert_username(*change)
            update = _poll_update(payload)
            if update is not None:
                poll_id = _poll_id(update)
                voter = _reactor_id(payload, me_id)
                if poll_id and voter:
                    store.upsert_raw_poll_vote(poll_id, voter, payload.get("timestamp"))
        return {"ok": True}

    return app


app = create_app()


def run_ingest() -> None:
    uvicorn.run(
        "imsc.ingest:app",
        host=os.environ.get("IMSC_INGEST_HOST", "0.0.0.0"),
        port=int(os.environ.get("IMSC_INGEST_PORT", "8000")),
        log_level="info",
    )
