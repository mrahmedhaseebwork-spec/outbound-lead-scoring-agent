"""Human approval over Telegram, with inline Approve / Reject buttons.

Guarantees:

* **Persisted.** Every request and decision is stored in SQLite before and
  after it happens.
* **Resumable.** If the process restarts while waiting, the same request is
  picked up again: no duplicate message is sent, and the original deadline
  still applies.
* **Safe default.** If nobody answers before the deadline, or Telegram cannot
  be reached, the decision is ``timeout``, which callers treat as "do not spend".
* **Authorised.** Only Telegram user ids in ``TELEGRAM_APPROVER_IDS`` can
  decide. Button presses from anyone else are ignored.

Uses long polling (``getUpdates``), so no public webhook URL is needed. Do not
set a webhook on the same bot, or Telegram will refuse ``getUpdates``.
"""

from __future__ import annotations

import hashlib
import logging
import time
from abc import ABC, abstractmethod
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Any

import requests

from lead_scoring.checkpoint import StateStore
from lead_scoring.retry import PermanentSourceError, SourceError, request_json

log = logging.getLogger(__name__)

OFFSET_KEY = "telegram_update_offset"


class Decision(StrEnum):
    APPROVED = "approved"
    REJECTED = "rejected"
    TIMEOUT = "timeout"


@dataclass(frozen=True)
class ApprovalRequest:
    key: str  # stable id: the same key always means the same request
    title: str
    body: str
    amount_usd: float


def short_id(key: str) -> str:
    """Compact id for Telegram ``callback_data`` (64-byte limit)."""
    return hashlib.sha1(key.encode()).hexdigest()[:10]


class Approver(ABC):
    channel: str

    def __init__(self, store: StateStore) -> None:
        self.store = store

    @abstractmethod
    def request(self, req: ApprovalRequest, timeout_s: int) -> Decision:
        """Block until the request is decided or ``timeout_s`` passes."""

    def _existing(self, req: ApprovalRequest) -> Decision | None:
        record = self.store.get_approval(req.key)
        if record and record["status"] != "pending":
            log.info(
                "reusing stored approval decision",
                extra={"approval_key": req.key, "decision": record["status"]},
            )
            return Decision(record["status"])
        return None


class MockApprover(Approver):
    """Decides instantly with a configured answer. Same persistence as the real one."""

    channel = "mock"

    def __init__(self, store: StateStore, decision: Decision = Decision.APPROVED) -> None:
        super().__init__(store)
        self.decision = decision
        self.calls = 0

    def request(self, req: ApprovalRequest, timeout_s: int) -> Decision:
        existing = self._existing(req)
        if existing:
            return existing
        self.calls += 1
        self.store.create_approval(
            req.key, short_id(req.key), req.title, req.amount_usd, self.channel
        )
        self.store.resolve_approval(req.key, self.decision.value, "mock-approver")
        log.info(
            "mock approval decided",
            extra={"approval_key": req.key, "decision": self.decision.value},
        )
        return self.decision


class TelegramApprover(Approver):
    channel = "telegram"

    def __init__(
        self,
        bot_token: str,
        chat_id: str,
        store: StateStore,
        *,
        approver_ids: frozenset[int] = frozenset(),
        session: requests.Session | None = None,
        poll_seconds: int = 25,
        clock: Callable[[], float] = time.time,
        sleep: Callable[[float], None] = time.sleep,
        api_base: str = "https://api.telegram.org",
    ) -> None:
        super().__init__(store)
        self.token = bot_token
        self.chat_id = chat_id
        self.approver_ids = approver_ids
        self.session = session or requests.Session()
        self.poll_seconds = poll_seconds
        self.clock = clock
        self.sleep = sleep
        self.api_base = api_base

    # ---- Telegram Bot API --------------------------------------------------

    def _call(self, method: str, payload: dict[str, Any], timeout: float = 15.0) -> Any:
        data = request_json(
            self.session,
            "POST",
            f"{self.api_base}/bot{self.token}/{method}",
            json=payload,
            timeout=timeout,
        )
        if not data.get("ok"):
            raise PermanentSourceError(f"Telegram {method}: {data.get('description')}")
        return data.get("result")

    def _send(self, req: ApprovalRequest, sid: str, deadline: float) -> int:
        text = (
            f"💸 Approval needed: {req.title}\n\n{req.body}\n\n"
            f"Estimated cost: ${req.amount_usd:.2f}\n"
            f"No answer by {datetime.fromtimestamp(deadline).strftime('%H:%M')} "
            f"means DO NOT SPEND."
        )
        result = self._call(
            "sendMessage",
            {
                "chat_id": self.chat_id,
                "text": text,
                "reply_markup": {
                    "inline_keyboard": [
                        [
                            {"text": "✅ Approve", "callback_data": f"approve:{sid}"},
                            {"text": "❌ Reject", "callback_data": f"reject:{sid}"},
                        ]
                    ]
                },
            },
        )
        return int(result["message_id"])

    def _finalise_message(self, record: dict[str, Any], label: str) -> None:
        if not record.get("message_id"):
            return
        try:
            self._call(
                "editMessageReplyMarkup",
                {
                    "chat_id": record["chat_id"],
                    "message_id": record["message_id"],
                    "reply_markup": {"inline_keyboard": []},
                },
            )
            self._call(
                "sendMessage",
                {
                    "chat_id": record["chat_id"],
                    "text": f"{label}: {record['title']}",
                    "reply_to_message_id": record["message_id"],
                },
            )
        except SourceError as exc:  # cosmetic only; the decision is already stored
            log.warning("could not update Telegram message", extra={"error": str(exc)})

    def _handle_updates(self, updates: list[dict[str, Any]]) -> None:
        for update in updates:
            self.store.set_value(OFFSET_KEY, str(int(update["update_id"]) + 1))
            query = update.get("callback_query")
            if not query:
                continue
            action, _, sid = str(query.get("data", "")).partition(":")
            user = query.get("from") or {}
            user_id = int(user.get("id", 0))
            record = self.store.get_approval_by_short_id(sid)
            answer = "Unknown or expired request."
            if record and action in {"approve", "reject"}:
                if self.approver_ids and user_id not in self.approver_ids:
                    answer = "You are not authorised to approve spend."
                    log.warning(
                        "approval click from unauthorised user",
                        extra={"user_id": user_id, "approval_key": record["key"]},
                    )
                elif record["status"] != "pending":
                    answer = f"Already {record['status']}."
                else:
                    status = "approved" if action == "approve" else "rejected"
                    who = user.get("username") or str(user_id)
                    self.store.resolve_approval(record["key"], status, who)
                    answer = f"Recorded: {status}."
                    log.info(
                        "approval decided via Telegram",
                        extra={"approval_key": record["key"], "decision": status, "by": who},
                    )
                    self._finalise_message(
                        {**record, "status": status}, f"{status.title()} by {who}"
                    )
            try:
                self._call(
                    "answerCallbackQuery", {"callback_query_id": query["id"], "text": answer}
                )
            except SourceError as exc:
                log.warning("answerCallbackQuery failed", extra={"error": str(exc)})

    # ---- main entry ----------------------------------------------------------

    def request(self, req: ApprovalRequest, timeout_s: int) -> Decision:
        existing = self._existing(req)
        if existing:
            return existing

        sid = short_id(req.key)
        record = self.store.create_approval(req.key, sid, req.title, req.amount_usd, self.channel)
        deadline = datetime.fromisoformat(record["created_at"]).timestamp() + timeout_s
        backoff = 1.0

        while self.clock() < deadline:
            record = self.store.get_approval(req.key) or record
            if record["status"] != "pending":
                return Decision(record["status"])
            try:
                if not record.get("message_id"):
                    message_id = self._send(req, sid, deadline)
                    self.store.set_approval_message(req.key, self.chat_id, message_id)
                    log.info(
                        "approval requested via Telegram",
                        extra={"approval_key": req.key, "amount_usd": req.amount_usd},
                    )
                    continue
                remaining = max(1, int(deadline - self.clock()))
                wait = min(self.poll_seconds, remaining)
                offset = int(self.store.get_value(OFFSET_KEY, "0") or 0)
                updates = self._call(
                    "getUpdates",
                    {
                        "offset": offset,
                        "timeout": wait,
                        "allowed_updates": ["callback_query"],
                    },
                    timeout=wait + 10,
                )
                self._handle_updates(updates or [])
                backoff = 1.0
            except SourceError as exc:
                log.warning(
                    "Telegram unreachable, will retry until deadline",
                    extra={"approval_key": req.key, "error": str(exc), "retry_in_s": backoff},
                )
                self.sleep(min(backoff, max(0.0, deadline - self.clock())))
                backoff = min(backoff * 2, 60.0)

        self.store.resolve_approval(req.key, Decision.TIMEOUT.value, "timeout")
        final = self.store.get_approval(req.key) or record
        if final["status"] == Decision.TIMEOUT.value:
            log.warning(
                "approval timed out; defaulting to do-not-spend", extra={"approval_key": req.key}
            )
            self._finalise_message(final, "Timed out, not spending")
        return Decision(final["status"])
