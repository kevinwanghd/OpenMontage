"""Runtime configuration model for OpenMontage.

Loads config.yaml, merges with env overrides, and provides typed access.
"""

from __future__ import annotations

from enum import Enum
from pathlib import Path
from typing import Optional

import yaml
from pydantic import BaseModel, Field, field_validator


class BudgetMode(str, Enum):
    OBSERVE = "observe"
    WARN = "warn"
    CAP = "cap"


class CheckpointPolicy(str, Enum):
    GUIDED = "guided"
    MANUAL_ALL = "manual_all"
    AUTO_NONCREATIVE = "auto_noncreative"


class LLMConfig(BaseModel):
    provider: str = "anthropic"
    model: Optional[str] = None
    temperature: float = 0.7
    max_tokens: int = 4096


class PricingExemption(BaseModel):
    """One explicit exemption from the pricing requirement (CARD-T19).

    A paid tool that cannot be priced is refused by the quota gate. The only
    way through is an entry here that names the tool **and** says why: an
    exemption without a reason is a silent hole in the budget, so it is
    rejected at load time instead of being quietly ignored.
    """

    tool: str
    reason: str

    @field_validator("tool", "reason")
    @classmethod
    def _not_blank(cls, value: str) -> str:
        text = (value or "").strip()
        if not text:
            raise ValueError("must not be empty")
        return text


class BudgetConfig(BaseModel):
    mode: BudgetMode = BudgetMode.WARN
    total_usd: float = 10.0
    reserve_pct: float = 0.10
    single_action_approval_usd: float = 0.50
    require_approval_for_new_paid_tool: bool = True
    #: CARD-T19: a paid call that cannot be priced cannot be checked against
    #: the daily cap, so it is refused unless it is exempted below.
    require_pricing: bool = True
    #: The tools allowed through anyway: ``[{tool, reason}, ...]``.
    pricing_exemptions: list[PricingExemption] = Field(default_factory=list)


class CheckpointConfig(BaseModel):
    policy: CheckpointPolicy = CheckpointPolicy.GUIDED
    storage_dir: str = "pipeline"


class OutputConfig(BaseModel):
    default_format: str = "mp4"
    default_codec: str = "libx264"
    default_audio_codec: str = "aac"
    default_resolution: str = "1920x1080"
    default_fps: int = 30
    default_crf: int = 23


class PathsConfig(BaseModel):
    pipeline_dir: str = "pipeline"
    library_dir: str = "library"
    styles_dir: str = "styles"
    skills_dir: str = "skills"
    output_dir: str = "output"


class RetentionConfig(BaseModel):
    """Retention policy and disk gate (CARD-T17, PRD §7.3).

    Every number here is a default the operator can change; nothing about
    the policy is hardcoded in the behaviour.
    """

    retention_days: int = 90
    delete_ratio: float = 0.744
    archive_mode: str = "move"
    protect_ledger_referenced: bool = False
    archive_dir: Optional[str] = None
    warn_disk_percent: float = 80.0
    pause_disk_percent: float = 90.0
    disk_gate_mode: str = "enforce"


class OpenMontageConfig(BaseModel):
    """Top-level runtime configuration."""

    llm: LLMConfig = Field(default_factory=LLMConfig)
    budget: BudgetConfig = Field(default_factory=BudgetConfig)
    checkpoint: CheckpointConfig = Field(default_factory=CheckpointConfig)
    output: OutputConfig = Field(default_factory=OutputConfig)
    paths: PathsConfig = Field(default_factory=PathsConfig)
    retention: RetentionConfig = Field(default_factory=RetentionConfig)

    @classmethod
    def load(cls, config_path: Optional[Path] = None) -> "OpenMontageConfig":
        """Load config from YAML file. Falls back to defaults if file missing."""
        if config_path is None:
            config_path = Path(__file__).resolve().parent.parent / "config.yaml"

        if config_path.exists():
            # YAML files are UTF-8 by default (YAML 1.2); opening them with the
            # locale encoding breaks the load on a GBK console.
            with open(config_path, encoding="utf-8") as f:
                raw = yaml.safe_load(f) or {}
            return cls.model_validate(raw)

        return cls()

    def resolve_path(self, key: str, project_root: Optional[Path] = None) -> Path:
        """Resolve a relative path from PathsConfig against project root."""
        if project_root is None:
            project_root = Path(__file__).resolve().parent.parent
        value = getattr(self.paths, key)
        return (project_root / value).resolve()
