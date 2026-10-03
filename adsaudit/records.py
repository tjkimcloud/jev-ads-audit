"""Canonical raw ad records: what every source adapter (and the CSV importer) produces.

One RawAd per library ad. Adapters write them as JSON files (one record or a list per file);
the normalize stage validates and stores them. Every text field is untrusted ad copy:

- strings are NFC-normalized and stripped; an empty string becomes None
- any control character other than newline and tab is a validation error naming the field
- unknown fields are errors at every level (`extra="forbid"`)

Validation errors carry field locations; callers report locations, never the offending values.
"""

from __future__ import annotations

import json
import unicodedata
from datetime import date, datetime
from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, TypeAdapter

Platform = Literal["linkedin", "meta", "google", "chatgpt"]
AdFormat = Literal[
    "image", "video", "carousel", "document", "message", "text", "spotlight", "event",
    "search", "display", "youtube", "card",
]
AssetKind = Literal["image", "video", "carousel_card", "document_page", "logo"]
Source = Literal["apify", "serpapi", "meta_api", "csv", "synthetic", "playwright"]

_ALLOWED_CONTROLS = {"\n", "\t"}


def _clean(value: Any) -> Any:
    if not isinstance(value, str):
        return value
    # Checked before stripping, so a control character at either edge is still an error.
    for ch in value:
        if ch not in _ALLOWED_CONTROLS and unicodedata.category(ch) == "Cc":
            raise ValueError(f"control character U+{ord(ch):04X} is not allowed")
    return unicodedata.normalize("NFC", value).strip() or None


Text = Annotated[str | None, BeforeValidator(_clean)]
"""Optional cleaned text: empty after stripping -> None."""

RequiredText = Annotated[str, BeforeValidator(_clean)]
"""Cleaned text that must be non-empty (None after cleaning fails the `str` check)."""


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class RawAdvertiser(_Strict):
    name: RequiredText
    platform_id: RequiredText
    kind: Text = None


class RawFlags(_Strict):
    thought_leader: bool = False
    partnership: bool = False
    lead_form: bool = False


class RawProvenance(_Strict):
    source: Source
    adapter_version: RequiredText
    collected_at: datetime
    filters: dict[str, Any] = Field(default_factory=dict)


class RawAsset(_Strict):
    kind: AssetKind
    source_url: Text = None
    position: int = Field(ge=0)
    width: int | None = Field(default=None, ge=1)
    height: int | None = Field(default=None, ge=1)
    duration_s: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    transcript: Text = None
    ocr_text: Text = None


class RawVariant(_Strict):
    body: Text = None
    headline: Text = None
    description: Text = None
    cta_text: Text = None
    display_url: Text = None
    destination_url: Text = None
    primary_text_cutoff: int | None = Field(default=None, ge=0)
    assets: list[RawAsset] = Field(default_factory=list)


class RawAd(_Strict):
    platform: Platform
    library_id: RequiredText
    sub_platform: Text = None
    advertiser: RawAdvertiser
    library_url: Text = None
    format: AdFormat
    regions: list[RequiredText] = Field(default_factory=list)
    first_seen: date | None = None
    last_seen: date | None = None
    still_active: bool | None = None
    paid_by: Text = None
    flags: RawFlags = Field(default_factory=RawFlags)
    variants: list[RawVariant] = Field(min_length=1)
    provenance: RawProvenance

    @property
    def record_id(self) -> str:
        return f"{self.platform}:{self.library_id}"


_ONE = TypeAdapter(RawAd)
_MANY = TypeAdapter(list[RawAd])


def load_raw_ads(path: Path) -> list[RawAd]:
    """Read one RawAd or a JSON list of them. Raises pydantic.ValidationError (bad JSON included);
    for a list, error locations start with the item index."""
    data = Path(path).read_bytes()
    if data.lstrip()[:1] == b"[":
        return _MANY.validate_json(data)
    return [_ONE.validate_json(data)]


def dump_raw_ad(ad: RawAd) -> str:
    """Canonical JSON text for one record: fixed field order, UTF-8, trailing newline."""
    return json.dumps(ad.model_dump(mode="json"), indent=2, ensure_ascii=False) + "\n"
