from pathlib import Path

import pytest

from mcp_proxmox_secure import approvals
from mcp_proxmox_secure.approvals import Store, Telegram


def test_claim_only_once(tmp_path: Path) -> None:
    s = Store(tmp_path / "db")
    a = s.add("c", "ssh", 107, {"command": "true"}, "because", "summary", ttl_s=60)
    assert s.claim(a.id, "tg:1")
    assert not s.claim(a.id, "tg:1")  # a replayed button press runs nothing
    assert s.get(a.id).status == approvals.RUNNING


def test_expired_cannot_be_claimed(tmp_path: Path) -> None:
    s = Store(tmp_path / "db")
    a = s.add("c", "ssh", 107, {"command": "true"}, "because", "summary", ttl_s=-1)
    assert not s.claim(a.id, "tg:1")
    assert s.get(a.id).status == approvals.EXPIRED


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("chat", "user", "data", "accepted"),
    [
        (42, 7, "approve:abc", True),
        (42, 8, "approve:abc", False),  # not an approver
        (99, 7, "approve:abc", False),  # other chat
        (42, 7, "delete:abc", False),  # unknown verb
    ],
)
async def test_only_approvers_in_the_chat(chat: int, user: int, data: str, accepted: bool) -> None:
    tg = Telegram("t", 42, frozenset({7}))
    calls = []

    async def fake_call(method: str, **payload: object) -> None:
        calls.append(method)

    tg._call = fake_call  # type: ignore[method-assign]
    decisions = []

    async def on_decision(action_id: str, approved: bool, approver: str, message_id: int | None) -> None:
        decisions.append((action_id, approved))

    query = {"id": "q", "from": {"id": user}, "message": {"chat": {"id": chat}}, "data": data}
    await tg._handle(query, on_decision)
    for t in list(tg._tasks):
        await t
    assert calls == ["answerCallbackQuery"]
    assert decisions == ([("abc", True)] if accepted else [])


@pytest.mark.anyio
async def test_buttons_removed_even_when_edit_fails() -> None:
    tg = Telegram("t", 42, frozenset({7}))
    calls = []

    async def fake_call(method: str, **payload: object) -> None:
        calls.append((method, payload.get("reply_markup")))
        if method == "editMessageText":
            raise RuntimeError("message is too long")

    tg._call = fake_call  # type: ignore[method-assign]
    await tg.edit(5, "x")
    assert calls == [("editMessageText", None), ("editMessageReplyMarkup", {"inline_keyboard": []})]
