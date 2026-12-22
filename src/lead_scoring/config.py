"""Configuration: scoring rules from YAML, secrets and runtime flags from the environment."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, Field, model_validator

from lead_scoring.models import SignalName


def _repo_root() -> Path:
    """Where config/ and data/ live: $LS_HOME, else the source checkout, else the cwd.

    The cwd fallback covers a non-editable install, where systemd and cron set
    the working directory to the app folder.
    """
    if os.getenv("LS_HOME"):
        return Path(os.environ["LS_HOME"])
    checkout = Path(__file__).resolve().parents[2]
    if (checkout / "config" / "scoring.yaml").exists():
        return checkout
    return Path.cwd()


REPO_ROOT = _repo_root()
DEFAULT_CONFIG = REPO_ROOT / "config" / "scoring.yaml"


class ConfigError(ValueError):
    """Configuration is missing or invalid."""


class EmployeeRange(BaseModel):
    min: int = Field(ge=0)
    max: int = Field(ge=1)

    @model_validator(mode="after")
    def _ordered(self) -> EmployeeRange:
        if self.min > self.max:
            raise ValueError("employees.min must be <= employees.max")
        return self


class IcpSubWeights(BaseModel):
    employees: float = Field(ge=0)
    industry: float = Field(ge=0)
    country: float = Field(ge=0)


class IcpConfig(BaseModel):
    employees: EmployeeRange
    industries: list[str]
    industry_aliases: dict[str, str] = Field(default_factory=dict)
    countries: list[str]
    country_groups: dict[str, list[str]] = Field(default_factory=dict)
    sub_weights: IcpSubWeights
    min_strength_for_paid_checks: float = Field(ge=0, le=1)


class PaidMediaConfig(BaseModel):
    min_active_ads: int = Field(default=1, ge=1)
    strength_both: float = Field(ge=0, le=1)
    strength_one: float = Field(ge=0, le=1)


class HiringConfig(BaseModel):
    role_keywords: list[str]
    exclude_keywords: list[str] = Field(default_factory=list)
    full_credit_roles: int = Field(ge=1)


class FundingConfig(BaseModel):
    window_months: float = Field(gt=0)
    full_credit_months: float = Field(ge=0)
    qualifying_rounds: list[str]

    @model_validator(mode="after")
    def _ordered(self) -> FundingConfig:
        if self.full_credit_months > self.window_months:
            raise ValueError("funding.full_credit_months must be <= window_months")
        return self


class LadderRung(BaseModel):
    level: str
    strength: float = Field(ge=0, le=1)
    patterns: list[str]


class SeniorityConfig(BaseModel):
    ladder: list[LadderRung]
    exclude_patterns: list[str] = Field(default_factory=list)
    normalise: dict[str, str] = Field(default_factory=dict)


class CostConfig(BaseModel):
    per_lookup_usd: dict[str, float]
    approval_threshold_usd: float = Field(ge=0)
    daily_budget_usd: float = Field(ge=0)
    approval_timeout_seconds: int = Field(ge=1)


class TierConfig(BaseModel):
    A: float = Field(ge=0, le=100)
    B: float = Field(ge=0, le=100)

    @model_validator(mode="after")
    def _ordered(self) -> TierConfig:
        if self.B > self.A:
            raise ValueError("tiers.B must be <= tiers.A")
        return self


class ScoringConfig(BaseModel):
    version: int
    weights: dict[SignalName, float]
    fire_threshold: float = Field(default=0.5, ge=0, le=1)
    tiers: TierConfig
    tier_a_requires_full_icp: bool = True
    missing_signal_policy: Literal["zero", "renormalize"] = "zero"
    icp: IcpConfig
    paid_media: PaidMediaConfig
    hiring: HiringConfig
    funding: FundingConfig
    seniority: SeniorityConfig
    costs: CostConfig

    @model_validator(mode="after")
    def _weights_complete(self) -> ScoringConfig:
        missing = [s.value for s in SignalName if s not in self.weights]
        if missing:
            raise ValueError(f"weights missing for: {', '.join(missing)}")
        if sum(self.weights.values()) <= 0:
            raise ValueError("weights must sum to more than 0")
        return self

    def fingerprint(self) -> str:
        """Short hash of the whole config, stored with every score for traceability."""
        raw = json.dumps(self.model_dump(mode="json"), sort_keys=True)
        return hashlib.sha256(raw.encode()).hexdigest()[:12]


def load_config(path: str | Path = DEFAULT_CONFIG) -> ScoringConfig:
    """Load and validate ``scoring.yaml``."""
    path = Path(path)
    if not path.exists():
        raise ConfigError(f"config not found: {path}")
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
        return ScoringConfig.model_validate(raw)
    except (yaml.YAMLError, ValueError) as exc:
        raise ConfigError(f"invalid config {path}: {exc}") from exc


def env_flag(name: str, default: bool) -> bool:
    """Read a boolean environment variable (1/true/yes/on)."""
    value = os.getenv(name)
    if value is None or not value.strip():
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def env_str(name: str) -> str | None:
    value = os.getenv(name, "").strip()
    return value or None
