"""Schema for workspace.yaml. One workspace = one project: a subject brand plus its competitors.

Validation runs on load, so a typo fails with its field path before any paid call happens.
"""

from __future__ import annotations

import re
from enum import StrEnum
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


class Channel(StrEnum):
    LINKEDIN = "linkedin"
    META = "meta"
    GOOGLE = "google"
    CHATGPT = "chatgpt"


PosInt = Annotated[int, Field(strict=True, ge=1)]
NonNegInt = Annotated[int, Field(strict=True, ge=0)]
NonNegFloat = Annotated[float, Field(strict=True, ge=0, allow_inf_nan=False)]


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class PlatformId(_Strict):
    id: str
    kind: Literal["page", "showcase", "legal_entity", "instagram", "display_name"]
    verified: bool = False

    @field_validator("id", mode="before")
    @classmethod
    def _id_must_be_quoted_string(cls, v: Any) -> Any:
        # YAML 1.1 reads 0123, 0x1F, 1:30, 1_000 as numbers; coercing them back would hit the wrong page.
        if not isinstance(v, str):
            raise ValueError('platform IDs must be quoted strings, e.g. id: "100000000000001"')
        return v


class Brand(_Strict):
    name: str = Field(min_length=1)
    role: Literal["subject", "competitor"]
    ids: dict[Channel, list[PlatformId]] = Field(default_factory=dict)
    notes: str = ""


class Subject(_Strict):
    name: str = Field(min_length=1)
    positioning: str = ""
    proof_points_path: str | None = None


class ChannelSampling(_Strict):
    pilot_per_brand: PosInt | Literal["all"] = 15
    full_per_brand: PosInt | Literal["all"] = 100
    lookback_months: PosInt = 12


class Budgets(_Strict):
    per_run_usd: dict[str, NonNegFloat] = Field(default_factory=dict)
    confirm_above_usd: NonNegFloat = 5.0


_REGION = re.compile(r"^(?:[A-Z]{2}|EU)$")


class Workspace(_Strict):
    name: str = Field(min_length=1)
    subject: Subject
    brands: list[Brand]
    channels: list[Channel] = Field(min_length=1)
    regions: list[str] = Field(default_factory=lambda: ["US"])
    sampling: dict[Channel, ChannelSampling] = Field(default_factory=dict)
    packs: list[str] = Field(default_factory=lambda: ["core"])
    providers: dict[str, str] = Field(default_factory=dict)
    budgets: Budgets = Field(default_factory=Budgets)
    alerts_enabled: bool = False
    retention_days: PosInt = 365
    access: list[str] = Field(default_factory=list)
    digest_owner: str | None = None
    review_capacity_minutes: NonNegInt = 45
    prompts: list[str] = Field(default_factory=list)

    @field_validator("regions", mode="before")
    @classmethod
    def _normalize_regions(cls, v: Any) -> Any:
        # Two-letter country codes (ISO 3166-1 alpha-2, plus UK) or "EU"; " us" becomes "US".
        if not isinstance(v, list):
            return v
        out = []
        for region in v:
            code = region.strip().upper() if isinstance(region, str) else region
            if not isinstance(code, str) or not _REGION.match(code):
                raise ValueError(f'regions must be two-letter country codes or "EU", got {region!r}')
            out.append(code)
        return out

    @model_validator(mode="after")
    def _check_brands(self) -> "Workspace":
        dup_ch = sorted({c.value for c in self.channels if self.channels.count(c) > 1})
        if dup_ch:
            raise ValueError(f"duplicate channels: {dup_ch}")
        stray = sorted(c.value for c in self.sampling if c not in self.channels)
        if stray:
            raise ValueError(f"sampling configured for channels not listed in 'channels': {stray}")
        names = [b.name for b in self.brands]
        dupes = sorted({n for n in names if names.count(n) > 1})
        if dupes:
            raise ValueError(f"duplicate brand names: {dupes}")
        subjects = [b for b in self.brands if b.role == "subject"]
        if len(subjects) != 1:
            raise ValueError(f"exactly one brand must have role 'subject', found {len(subjects)}")
        if subjects[0].name != self.subject.name:
            raise ValueError(
                f"subject.name {self.subject.name!r} must match the subject brand {subjects[0].name!r}"
            )
        return self

    def sampling_for(self, channel: Channel) -> ChannelSampling:
        return self.sampling.get(channel, ChannelSampling())
