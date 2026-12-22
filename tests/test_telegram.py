"""Telegram approval: buttons, persistence, resume, authorisation, timeout."""

from __future__ import annotations

import time
from typing import Any

import requests

from fakes import FakeResponse, FakeSession
from lead_scoring.approval import ApprovalRequest, Decision, TelegramApprover
from lead_scoring.approval.telegram import short_id
from lead_scoring.checkpoint import StateStore

REQ = ApprovalRequest(key="run-1:paid-batch", title="paid lookups", body="b", amount_usd=2.5)
SID = short_id(REQ.key)


class FakeClock:
    def __init__(self) -> None:
        self.now = time.time()

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += max(seconds, 1.0)


def bot(
    clicks: list[dict[str, Any]], *, fail_first: int = 0, clock: FakeClock | None = None
) -> FakeSession:
    """A bot that serves ``clicks`` as callback updates, one per getUpdates call.

    With no clicks left, getUpdates behaves like a real long poll and advances
    ``clock`` by its full timeout.
    """
    state = {"update_id": 100, "failures": fail_first}

    def handler(method: str, url: str, kwargs: dict[str, Any]) -> FakeResponse | Exception:
        api = url.rsplit("/", 1)[-1]
        if state["failures"] > 0:
            state["failures"] -= 1
            return requests.ConnectionError("network down")
        if api == "sendMessage":
            return FakeResponse(body={"ok": True, "result": {"message_id": 555}})
        if api == "getUpdates":
            if not clicks:
                if clock is not None:
                    clock.now += kwargs["json"]["timeout"]
                return FakeResponse(body={"ok": True, "result": []})
            click = clicks.pop(0)
            state["update_id"] += 1
            return FakeResponse(
                body={
                    "ok": True,
                    "result": [
                        {
                            "update_id": state["update_id"],
                            "callback_query": {
                                "id": "cb1",
                                "data": click["data"],
                                "from": {"id": click["user"], "username": "ops"},
                            },
                        }
                    ],
                }
            )
        return FakeResponse(body={"ok": True, "result": True})

    return FakeSession(handler)


def approver(
    store: StateStore, session: FakeSession, clock: FakeClock, ids: frozenset[int] = frozenset({42})
) -> TelegramApprover:
    return TelegramApprover(
        "token",
        "-100",
        store,
        approver_ids=ids,
        session=session,
        poll_seconds=5,
        clock=clock,
        sleep=clock.sleep,
    )


def api_calls(session: FakeSession, name: str) -> list[dict[str, Any]]:
    return [kw.get("json", {}) for _, url, kw in session.calls if url.endswith(name)]


def test_approve_button(store: StateStore) -> None:
    session = bot([{"data": f"approve:{SID}", "user": 42}])
    decision = approver(store, session, FakeClock()).request(REQ, timeout_s=300)
    assert decision is Decision.APPROVED
    sent = api_calls(session, "sendMessage")[0]
    buttons = sent["reply_markup"]["inline_keyboard"][0]
    assert [b["callback_data"] for b in buttons] == [f"approve:{SID}", f"reject:{SID}"]
    record = store.get_approval(REQ.key)
    assert record["status"] == "approved" and record["decided_by"] == "ops"
    assert store.get_value("telegram_update_offset") == "102"


def test_reject_button(store: StateStore) -> None:
    session = bot([{"data": f"reject:{SID}", "user": 42}])
    assert approver(store, session, FakeClock()).request(REQ, 300) is Decision.REJECTED


def test_unauthorised_click_is_ignored_then_times_out(store: StateStore) -> None:
    clock = FakeClock()
    session = bot([{"data": f"approve:{SID}", "user": 999}], clock=clock)
    decision = approver(store, session, clock).request(REQ, timeout_s=60)
    assert decision is Decision.TIMEOUT
    answers = api_calls(session, "answerCallbackQuery")
    assert "not authorised" in answers[0]["text"]


def test_timeout_is_safe_default(store: StateStore) -> None:
    clock = FakeClock()
    session = bot([], clock=clock)
    assert approver(store, session, clock).request(REQ, timeout_s=20) is Decision.TIMEOUT
    assert store.get_approval(REQ.key)["status"] == "timeout"
    waits = [kw["timeout"] for kw in api_calls(session, "getUpdates")]
    assert waits and all(w <= 5 for w in waits)


def test_telegram_unreachable_times_out_without_crashing(store: StateStore) -> None:
    clock = FakeClock()
    session = bot([], fail_first=10_000)
    assert approver(store, session, clock).request(REQ, timeout_s=30) is Decision.TIMEOUT


def test_recovers_after_network_errors(store: StateStore) -> None:
    session = bot([{"data": f"approve:{SID}", "user": 42}], fail_first=2)
    assert approver(store, session, FakeClock()).request(REQ, 300) is Decision.APPROVED


def test_resume_does_not_resend(store: StateStore) -> None:
    # First process sends the message, then "crashes" (times out of its own patience).
    first = bot([], clock=FakeClock())
    store.create_approval(REQ.key, SID, REQ.title, REQ.amount_usd, "telegram")
    store.set_approval_message(REQ.key, "-100", 555)
    # Second process picks up the pending request and gets the click.
    second = bot([{"data": f"approve:{SID}", "user": 42}])
    assert approver(store, second, FakeClock()).request(REQ, 300) is Decision.APPROVED
    assert api_calls(second, "sendMessage")[0].get("reply_to_message_id") == 555  # follow-up only
    assert not first.calls


def test_decided_request_is_not_asked_again(store: StateStore) -> None:
    approver(store, bot([{"data": f"approve:{SID}", "user": 42}]), FakeClock()).request(REQ, 300)
    again = bot([], clock=FakeClock())
    assert approver(store, again, FakeClock()).request(REQ, 300) is Decision.APPROVED
    assert not again.calls
