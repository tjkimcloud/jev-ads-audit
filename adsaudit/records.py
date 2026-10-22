"""Canonical raw ad records: what every source adapter (and the CSV importer) produces.

One RawAd per library ad. Adapters write them as JSON files (one record or a list per file);
the normalize stage validates and stores them. Every text field is untrusted ad copy:

- strings are NFC-normalized and stripped; an empty string becomes None
- any control character other than newline and tab is a validation error naming the field
- unknown fields are errors at every level (`extra="forbid"`), and so are duplicate JSON keys
- `library_id` is a safe identifier (LIBRARY_ID_PATTERN, no ".."): it becomes part of record,
  variant and asset IDs and of file names

Validation errors carry field locations; callers report locations, never the offending values.
"""

from __future__ import annotations

import json
import re
import unicodedata
from datetime import date, datetime
from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic import AfterValidator, BaseModel, BeforeValidator, ConfigDict, Field, TypeAdapter

Platform = Literal["linkedin", "meta", "google", "chatgpt"]
AdFormat = Literal[
    "image", "video", "carousel", "document", "message", "text", "spotlight", "event",
    "search", "display", "youtube", "card",
]
AssetKind = Literal["image", "video", "carousel_card", "document_page", "logo"]
Source = Literal["apify", "serpapi", "meta_api", "csv", "synthetic", "playwright"]

_ALLOWED_CONTROLS = {"\n", "\t"}
LIBRARY_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")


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


def _check_library_id(value: str) -> str:
    if not LIBRARY_ID_PATTERN.match(value) or ".." in value:
        raise ValueError(
            "library_id must be 1-128 letters, digits, '.', '_' or '-', start with a letter or digit, "
            "and not contain '..'"
        )
    return value


LibraryId = Annotated[str, BeforeValidator(_clean), AfterValidator(_check_library_id)]


class RawRecordError(ValueError):
    """A raw file that isn't well-formed JSON (or repeats a key). The message never quotes values."""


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
    headline: Text = None  # carousel card headline
    destination_url: Text = None  # carousel card link, when cards link to different pages
    position: int = Field(ge=0)
    width: int | None = Field(default=None, ge=1)
    height: int | None = Field(default=None, ge=1)
    duration_s: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    transcript: Text = None
    ocr_text: Text = None


def _drop_empty(values: list[str | None]) -> list[str]:
    return [v for v in values if v is not None]


class RawVariant(_Strict):
    body: Text = None
    headline: Text = None
    # Google search ads: headlines 1..n as a list, so a "|" inside one never splits it.
    headlines: Annotated[list[Text], AfterValidator(_drop_empty)] = Field(default_factory=list)
    sender: Text = None  # message (conversation) ads: who the message comes from
    description: Text = None
    cta_text: Text = None
    display_url: Text = None
    destination_url: Text = None
    primary_text_cutoff: int | None = Field(default=None, ge=0)
    assets: list[RawAsset] = Field(default_factory=list)


class RawAd(_Strict):
    platform: Platform
    library_id: LibraryId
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


def _no_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in pairs:
        if key in out:
            raise RawRecordError(f"duplicate JSON key {key!r}")
        out[key] = value
    return out


def _no_constants(name: str) -> Any:
    raise RawRecordError(f"{name} is not valid JSON")


def parse_raw_ads(data: bytes) -> list[RawAd]:
    """Parse and validate one RawAd or a JSON list of them.

    The bytes must be UTF-8 (a BOM is allowed). Raises RawRecordError for non-UTF-8 text,
    malformed JSON or a duplicate key, pydantic.ValidationError for
    schema errors (for a list, error locations start with the item index).
    """
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise RawRecordError("not UTF-8 text") from None
    try:
        parsed = json.loads(text, object_pairs_hook=_no_duplicate_keys, parse_constant=_no_constants)
    except json.JSONDecodeError as e:
        raise RawRecordError(f"invalid JSON at line {e.lineno}, column {e.colno}: {e.msg}") from None
    if isinstance(parsed, list):
        return _MANY.validate_python(parsed)
    return [_ONE.validate_python(parsed)]


def load_raw_ads(path: Path) -> list[RawAd]:
    """Read a raw file and parse it with parse_raw_ads."""
    return parse_raw_ads(Path(path).read_bytes())


def dump_raw_ad(ad: RawAd) -> str:
    """Canonical JSON text for one record: fixed field order, UTF-8, trailing newline."""
    return json.dumps(ad.model_dump(mode="json"), indent=2, ensure_ascii=False) + "\n"
