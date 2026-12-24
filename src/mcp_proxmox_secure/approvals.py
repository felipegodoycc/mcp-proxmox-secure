"""Pending actions and their approval by a person in Telegram.

A tool that changes something never runs it by itself: it stores the exact
action, sends it to Telegram with Approve and Reject buttons, and waits up to a
minute for the outcome before returning the id. Only a button press from an allowed Telegram user, in the configured
chat, before the action expires, moves it on. The pending -> running transition
is a single conditional UPDATE, so a replayed or doubled callback runs nothing.
"""

from __future__ import annotations

import asyncio
import json
import logging
import secrets
import sqlite3
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

log = logging.getLogger(__name__)

Decision = Callable[[str, bool, str, "int | None"], Awaitable[None]]

PENDING, RUNNING, DONE, FAILED, REJECTED, EXPIRED = "pending", "running", "done", "failed", "rejected", "expired"


@dataclass
class Action:
    id: str
    created: float
    expires: float
    client: str
    kind: str
    vmid: int
    params: dict[str, Any]
    reason: str
    summary: str
    status: str
    approver: str | None = None
    result: str | None = None


class Store:
    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(path, isolation_level=None, check_same_thread=False)
        self._db.execute(
            "CREATE TABLE IF NOT EXISTS actions (id TEXT PRIMARY KEY, created REAL, expires REAL, client TEXT,"
            " kind TEXT, vmid INTEGER, params TEXT, reason TEXT, summary TEXT, status TEXT, approver TEXT,"
            " result TEXT)"
        )

    def add(self, client: str, kind: str, vmid: int, params: dict[str, Any], reason: str, summary: str,
            ttl_s: float) -> Action:  # fmt: skip
        now = time.time()
        a = Action(secrets.token_hex(6), now, now + ttl_s, client, kind, vmid, params, reason, summary, PENDING)
        self._db.execute(
            "INSERT INTO actions VALUES (?,?,?,?,?,?,?,?,?,?,NULL,NULL)",
            (a.id, a.created, a.expires, a.client, a.kind, a.vmid, json.dumps(a.params), a.reason, a.summary, a.status),
        )
        return a

    def get(self, action_id: str) -> Action | None:
        row = self._db.execute(
            "SELECT id, created, expires, client, kind, vmid, params, reason, summary, status, approver, result"
            " FROM actions WHERE id = ?",
            (action_id,),
        ).fetchone()
        if row is None:
            return None
        a = Action(*row)
        a.params = json.loads(row[6])
        if a.status == PENDING and time.time() > a.expires:
            self.finish(a.id, EXPIRED, "nobody approved it in time", from_status=PENDING)
            a.status = EXPIRED
        return a

    def claim(self, action_id: str, approver: str) -> bool:
        """Atomically move a live pending action to running. False if it was not pending or expired."""
        cur = self._db.execute(
            "UPDATE actions SET status = ?, approver = ? WHERE id = ? AND status = ? AND expires >= ?",
            (RUNNING, approver, action_id, PENDING, time.time()),
        )
        return cur.rowcount == 1

    def finish(self, action_id: str, status: str, result: str, from_status: str, approver: str | None = None) -> bool:
        cur = self._db.execute(
            "UPDATE actions SET status = ?, result = ?, approver = COALESCE(?, approver) WHERE id = ? AND status = ?",
            (status, result, approver, action_id, from_status),
        )
        return cur.rowcount == 1


class Telegram:
    def __init__(self, token: str, chat_id: int, approvers: frozenset[int]) -> None:
        self._api = f"https://api.telegram.org/bot{token}"
        self._http = httpx.AsyncClient(timeout=70)
        self.chat_id = chat_id
        self.approvers = approvers
        self._tasks: set[asyncio.Task[None]] = set()

    async def aclose(self) -> None:
        await self._http.aclose()

    async def _call(self, method: str, **payload: Any) -> Any:
        resp = await self._http.post(f"{self._api}/{method}", json=payload)
        body = resp.json()
        if not body.get("ok"):
            raise RuntimeError(f"telegram {method}: {body.get('description', resp.status_code)}")
        return body["result"]

    # Messages are Telegram HTML. Every value that comes from the model, a guest or a command is
    # escaped with html.escape by the caller, so it cannot inject formatting or links.
    async def ask(self, a: Action) -> None:
        await self._call(
            "sendMessage",
            chat_id=self.chat_id,
            text=a.summary,
            parse_mode="HTML",
            link_preview_options={"is_disabled": True},
            reply_markup={"inline_keyboard": [[
                {"text": "✅ Approve", "callback_data": f"approve:{a.id}"},
                {"text": "❌ Reject", "callback_data": f"reject:{a.id}"},
            ]]},
        )  # fmt: skip

    async def notify(self, text: str, reply_to: int | None = None) -> None:
        payload: dict[str, Any] = {"parse_mode": "HTML", "link_preview_options": {"is_disabled": True}}
        if reply_to is not None:
            payload["reply_parameters"] = {"message_id": reply_to, "allow_sending_without_reply": True}
        await self._call("sendMessage", chat_id=self.chat_id, text=text[:4000], **payload)

    async def edit(self, message_id: int, text: str) -> None:
        """Replace an approval message's text and remove its buttons. Best effort: failures are only logged.

        editMessageText without reply_markup drops the inline keyboard. If the edit fails (e.g. the
        text grew past Telegram's limit), the buttons are still removed so nobody presses them again.
        """
        try:
            await self._call("editMessageText", chat_id=self.chat_id, message_id=message_id, text=text[:4000],
                             parse_mode="HTML", link_preview_options={"is_disabled": True})  # fmt: skip
        except Exception as e:
            log.warning("could not edit message %s: %s", message_id, e)
            try:
                await self._call("editMessageReplyMarkup", chat_id=self.chat_id, message_id=message_id,
                                 reply_markup={"inline_keyboard": []})  # fmt: skip
            except Exception as e2:
                log.warning("could not remove buttons from message %s: %s", message_id, e2)

    async def poll(self, on_decision: Decision) -> None:
        """Long-poll button presses forever; hand valid ones to on_decision(action_id, approved, approver, msg id)."""
        offset = 0
        while True:
            try:
                updates = await self._call("getUpdates", offset=offset, timeout=50, allowed_updates=["callback_query"])
            except Exception as e:  # network blips must not kill the approval loop
                log.warning("telegram polling failed: %s", e)
                await asyncio.sleep(5)
                continue
            for u in updates:
                offset = u["update_id"] + 1
                q = u.get("callback_query")
                if q:
                    await self._handle(q, on_decision)

    async def _handle(self, q: dict[str, Any], on_decision: Decision) -> None:
        user = q.get("from", {})
        chat = q.get("message", {}).get("chat", {}).get("id")
        verb, _, action_id = str(q.get("data", "")).partition(":")
        allowed = chat == self.chat_id and user.get("id") in self.approvers and verb in ("approve", "reject")
        try:
            await self._call(
                "answerCallbackQuery",
                callback_query_id=q["id"],
                text="Received" if allowed else "You are not allowed to approve actions",
            )
        except Exception as e:
            log.warning("answerCallbackQuery failed: %s", e)
        if not allowed:
            log.warning("ignored callback from user %s in chat %s", user.get("id"), chat)
            return
        approver = f"telegram:{user.get('id')}:{user.get('username', '')}"
        # Run in the background so a long action does not stop other buttons from being handled.
        message_id = q.get("message", {}).get("message_id")
        task = asyncio.create_task(on_decision(action_id, verb == "approve", approver, message_id))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
