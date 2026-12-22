"""HubSpot write-back: tier, score, reason and scored_at on company records.

Safety properties:

* **Dry run by default.** Nothing is written unless dry run is switched off
  explicitly. A dry run writes the exact payload it would send to a JSON file.
* **Idempotent.** Current CRM values are read first. Companies whose tier,
  score and reason are unchanged are skipped, so re-running a scoring batch
  writes nothing. If the read fails, a local ledger of the last pushed
  fingerprint is used instead.
* **Rate limited.** A token bucket keeps requests under HubSpot's limit, and
  429 responses are retried using the ``Retry-After`` header.
"""

from __future__ import annotations

import json
import logging
from abc import ABC, abstractmethod
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol

import requests

from lead_scoring.models import Score
from lead_scoring.retry import (
    PermanentSourceError,
    RateLimiter,
    SourceError,
    request_json,
    retry_call,
)

log = logging.getLogger(__name__)

PROP_TIER = "lead_tier"
PROP_SCORE = "lead_score"
PROP_REASON = "lead_score_reason"
PROP_SCORED_AT = "lead_scored_at"
PROPERTIES = (PROP_TIER, PROP_SCORE, PROP_REASON, PROP_SCORED_AT)

BATCH_SIZE = 100  # HubSpot batch endpoints accept at most 100 inputs


def to_properties(score: Score) -> dict[str, str]:
    """CRM property values for one score. HubSpot datetimes take epoch milliseconds."""
    return {
        PROP_TIER: score.tier.value,
        PROP_SCORE: str(score.score),
        PROP_REASON: score.reason,
        PROP_SCORED_AT: str(int(score.scored_at.timestamp() * 1000)),
    }


def unchanged(current: dict[str, Any] | None, score: Score) -> bool:
    """True if the CRM already holds this tier, score and reason."""
    if not current:
        return False
    try:
        current_score = int(float(current.get(PROP_SCORE) or -1))
    except ValueError:
        return False
    return (
        current.get(PROP_TIER) == score.tier.value
        and current_score == score.score
        and (current.get(PROP_REASON) or "") == score.reason
    )


class CRMWriter(ABC):
    """Reads and batch-updates company properties."""

    @abstractmethod
    def read(self, ids: list[str]) -> dict[str, dict[str, Any]]:
        """Current scoring properties keyed by record id. Missing ids are omitted."""

    @abstractmethod
    def batch_update(self, updates: list[dict[str, Any]]) -> int:
        """Apply ``[{"id": ..., "properties": {...}}]``. Returns records updated."""


class MockHubSpotWriter(CRMWriter):
    """A local JSON file standing in for HubSpot, so idempotency is visible across runs."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self.records: dict[str, dict[str, Any]] = (
            json.loads(self.path.read_text(encoding="utf-8")) if self.path.exists() else {}
        )
        self.update_calls = 0

    def read(self, ids: list[str]) -> dict[str, dict[str, Any]]:
        return {i: dict(self.records[i]) for i in ids if i in self.records}

    def batch_update(self, updates: list[dict[str, Any]]) -> int:
        if len(updates) > BATCH_SIZE:
            raise ValueError(f"batch of {len(updates)} exceeds HubSpot limit of {BATCH_SIZE}")
        self.update_calls += 1
        for item in updates:
            self.records.setdefault(item["id"], {}).update(item["properties"])
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(self.records, indent=2, sort_keys=True), encoding="utf-8")
        return len(updates)


class RealHubSpotWriter(CRMWriter):
    """HubSpot CRM v3 batch read / batch update for companies (private app token)."""

    BASE = "https://api.hubapi.com"

    def __init__(
        self, token: str, rate_per_sec: float = 8.0, session: requests.Session | None = None
    ) -> None:
        self.session = session or requests.Session()
        self.session.headers.update(
            {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
        )
        self.limiter = RateLimiter(rate_per_sec)

    def _post(self, path: str, body: dict[str, Any]) -> Any:
        def call() -> Any:
            self.limiter.acquire()
            return request_json(self.session, "POST", f"{self.BASE}{path}", json=body)

        return retry_call(call, attempts=5, base_delay=1.0, label=f"hubspot {path}")

    def read(self, ids: list[str]) -> dict[str, dict[str, Any]]:
        found: dict[str, dict[str, Any]] = {}
        for chunk in _chunks(ids, BATCH_SIZE):
            data = self._post(
                "/crm/v3/objects/companies/batch/read",
                {
                    "properties": list(PROPERTIES),
                    "inputs": [{"id": i} for i in chunk],
                },
            )
            for row in data.get("results", []):
                found[str(row["id"])] = row.get("properties") or {}
        return found

    def batch_update(self, updates: list[dict[str, Any]]) -> int:
        data = self._post("/crm/v3/objects/companies/batch/update", {"inputs": updates})
        return len(data.get("results", updates))

    def _property_exists(self, name: str) -> bool:
        try:
            request_json(self.session, "GET", f"{self.BASE}/crm/v3/properties/companies/{name}")
        except PermanentSourceError as exc:
            if "HTTP 404" in str(exc):
                return False
            raise
        return True

    def ensure_properties(self) -> list[str]:
        """Create the four custom company properties if missing. Returns names created."""
        definitions: list[dict[str, Any]] = [
            {
                "name": PROP_TIER,
                "label": "Lead tier",
                "type": "enumeration",
                "fieldType": "select",
                "options": [
                    {"label": t, "value": t, "displayOrder": i} for i, t in enumerate("ABC")
                ],
            },
            {"name": PROP_SCORE, "label": "Lead score", "type": "number", "fieldType": "number"},
            {
                "name": PROP_REASON,
                "label": "Lead score reason",
                "type": "string",
                "fieldType": "textarea",
            },
            {
                "name": PROP_SCORED_AT,
                "label": "Lead scored at",
                "type": "datetime",
                "fieldType": "date",
            },
        ]
        created = []
        for definition in definitions:
            if self._property_exists(str(definition["name"])):
                continue
            self._post(
                "/crm/v3/properties/companies", {**definition, "groupName": "companyinformation"}
            )
            created.append(str(definition["name"]))
        return created


class Ledger(Protocol):
    def get_fingerprints(self, company_ids: list[str]) -> dict[str, str]: ...
    def set_fingerprints(self, items: dict[str, str]) -> None: ...


@dataclass
class SyncResult:
    dry_run: bool
    to_update: int = 0
    updated: int = 0
    unchanged: int = 0
    skipped_no_crm_id: int = 0
    failed: int = 0
    payload_path: str | None = None
    errors: list[str] = field(default_factory=list)


class HubSpotSync:
    """Pushes scores to the CRM in idempotent batches."""

    def __init__(
        self,
        writer: CRMWriter,
        ledger: Ledger,
        *,
        dry_run: bool = True,
        payload_path: str | Path | None = None,
    ) -> None:
        self.writer = writer
        self.ledger = ledger
        self.dry_run = dry_run
        self.payload_path = Path(payload_path) if payload_path else None

    def push(self, scores: Iterable[Score]) -> SyncResult:
        result = SyncResult(dry_run=self.dry_run)
        scores = list(scores)
        with_id = [s for s in scores if s.hubspot_id]
        result.skipped_no_crm_id = len(scores) - len(with_id)
        ids = [str(s.hubspot_id) for s in with_id]

        try:
            current = self.writer.read(ids)
            source = "crm"
        except SourceError as exc:
            log.warning("CRM read failed, falling back to local ledger", extra={"error": str(exc)})
            current = {}
            source = "ledger"
        ledger = self.ledger.get_fingerprints([s.company_id for s in with_id])

        pending: list[Score] = []
        for score in with_id:
            same = (
                unchanged(current.get(str(score.hubspot_id)), score)
                if source == "crm"
                else ledger.get(score.company_id) == score.fingerprint()
            )
            if same:
                result.unchanged += 1
            else:
                pending.append(score)
        result.to_update = len(pending)

        updates = [{"id": str(s.hubspot_id), "properties": to_properties(s)} for s in pending]
        if self.payload_path:
            self.payload_path.parent.mkdir(parents=True, exist_ok=True)
            self.payload_path.write_text(
                json.dumps(
                    {
                        "dry_run": self.dry_run,
                        "generated_at": datetime.now(UTC).isoformat(timespec="seconds"),
                        "inputs": updates,
                    },
                    indent=2,
                ),
                encoding="utf-8",
            )
            result.payload_path = str(self.payload_path)

        if self.dry_run:
            log.info(
                "dry run: CRM not written",
                extra={"would_update": len(updates), "unchanged": result.unchanged},
            )
            return result

        by_crm_id = {str(s.hubspot_id): s for s in pending}
        for chunk in _chunks(updates, BATCH_SIZE):
            try:
                result.updated += self.writer.batch_update(chunk)
            except SourceError as exc:
                result.failed += len(chunk)
                result.errors.append(str(exc))
                log.error("CRM batch failed", extra={"size": len(chunk), "error": str(exc)})
                continue
            self.ledger.set_fingerprints(
                {
                    by_crm_id[item["id"]].company_id: by_crm_id[item["id"]].fingerprint()
                    for item in chunk
                }
            )
        return result


def _chunks(items: list[Any], size: int) -> Iterable[list[Any]]:
    for start in range(0, len(items), size):
        yield items[start : start + size]
