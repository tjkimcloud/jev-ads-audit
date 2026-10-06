"""Question packs: load, merge and validate them, and build Jev requests from element rows.

A pack is a YAML file `<name>.yaml` in the `adsaudit.question_packs` package, loaded through
importlib.resources so it ships in the wheel (format documented at the top of `core.yaml`).
`load_packs(names)` resolves a list of packs in order:

- Option sets merge by name: a later pack's set replaces an earlier one's (that's how an
  industry pack swaps core's generic pain/promise/persona options for its own).
- Questions merge by element. A question id must be unique across every element and pack
  (the judgments key has no pack column); a repeated id is an error, never a silent override.
- An option is {definition, example, exclusion (optional)}. A choice shows Jev all three as the
  option's criterion text: "<definition> Example: <example> <exclusion>".
- `options_from` copies an option set into a choice's criteria. `noul_per_option` expands into
  one noul per option (minus `exclude`), with ids `<question>.<option>`, filling the
  `instructions_template` slots `{definition}` and `{example}` (exclusions are for choices only).
- Every instruction gets its pack's `injection_note` appended.
- Every element's questions pass `client.validate_questions`, and every choice must include a
  fallback option (other, unclear, none or mixed_unclear; design spec 4.1 #6).
- `only_if` is `payload.<field>` or `facts.<key>`: the question is asked only when that payload
  field, or that key of the row's `facts` JSON (code facts, never sent to Jev), is truthy.
- `pack_version` is "core@1+b2b-data@1#<sha8>", the sha8 hashing every resolved definition, so
  any change to wording, options, thresholds or the note gives a new version.
- A pack marked `frozen: true` must carry `frozen_hash` = `pack_content_hash` of its content;
  any edit after freezing fails the load.

`build_requests(element_row, resolved)` turns one `elements` row into Jev requests: state is that
element's payload, exactly as stored, and nothing else (spec 4.1 #1). Two-step hooks: when the row
has `candidates` (keys c0..c3), the first request is the `hook_candidate` choice over those keys;
the second request (`needs_hook_choice`) gets the chosen line as `payload["text"]` via
`with_hook_choice`. Payload shapes are documented in `adsaudit.elements`.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from importlib import resources
from importlib.resources.abc import Traversable
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from adsaudit.errors import UserError
from adsaudit.judge.client import JevValidationError, validate_questions

PACKS_PACKAGE = "adsaudit.question_packs"
PACKS_DIR: Traversable = resources.files(PACKS_PACKAGE)

FALLBACK_OPTIONS = frozenset({"other", "unclear", "none", "mixed_unclear"})
HOOK_CANDIDATE_ID = "hook_candidate"
HOOK_ELEMENT = "hook"
HOOK_FIELD = "text"

_NAME = re.compile(r"^[a-z0-9][a-z0-9-]*$")
_ID = re.compile(r"^[a-z][a-z0-9_]*$")
_CANDIDATE_KEY = re.compile(r"^c[0-3]$")
_ONLY_IF = re.compile(r"^(payload|facts)\.([a-z][a-z0-9_]*)$")
_DEFINITION_SLOT = "{definition}"
_EXAMPLE_SLOT = "{example}"
_KEY_SLOT = "{key}"
_HASH_EXCLUDED = ("frozen", "frozen_hash")


class PackError(UserError):
    """A question pack can't be loaded: missing, malformed, invalid, or edited after freezing."""


class RequestBuildError(ValueError):
    """An elements row can't be turned into a request (bad JSON, bad candidates, no hash)."""


# --- file schema ------------------------------------------------------------------------------


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)




class _OptionDef(_Strict):
    definition: str = Field(min_length=1)
    example: str = Field(min_length=1)
    exclusion: str | None = None

    def render(self) -> str:
        parts = [self.definition.strip(), f"Example: {self.example.strip()}"]
        if self.exclusion:
            parts.append(self.exclusion.strip())
        return " ".join(parts)


class _QuestionDef(_Strict):
    type: Literal["choice", "noul", "score", "noul_per_option"]
    instructions: str | None = None
    instructions_template: str | None = None
    # Choice: option -> {definition, example, exclusion}. Score: a list of level descriptions.
    criteria: dict[str, _OptionDef] | list[str] | None = None
    options_from: str | None = None
    exclude: list[str] = Field(default_factory=list)
    only_if: str | None = None
    review_threshold: float | int | None = None

    @model_validator(mode="after")
    def _shape(self) -> _QuestionDef:
        if self.type == "noul_per_option":
            if not self.options_from:
                raise ValueError("noul_per_option needs options_from")
            if not self.instructions_template or _DEFINITION_SLOT not in self.instructions_template:
                raise ValueError("noul_per_option needs an instructions_template containing {definition}")
            if self.instructions or self.criteria:
                raise ValueError("noul_per_option takes instructions_template, not instructions or criteria")
        else:
            if self.instructions_template or self.exclude:
                raise ValueError("instructions_template and exclude are only for noul_per_option")
            if self.options_from and self.type != "choice":
                raise ValueError("options_from is only for choice and noul_per_option")
            if self.options_from and self.criteria:
                raise ValueError("give criteria or options_from, not both")
            if self.type == "noul" and self.criteria:
                raise ValueError("a noul question has no criteria")
            if self.type == "choice" and not (self.criteria or self.options_from):
                raise ValueError("a choice question needs criteria or options_from")
            if self.type == "choice" and isinstance(self.criteria, list):
                raise ValueError("choice criteria must be a map of option -> description")
        if self.only_if is not None and not _ONLY_IF.match(self.only_if):
            raise ValueError(
                f"only_if must be payload.<field> or facts.<key> (lowercase, underscores), got {self.only_if!r}"
            )
        if self.review_threshold is not None:
            low_noul = self.type in ("noul", "noul_per_option")
            high = 0.5 if low_noul else 1.0
            if not 0 < self.review_threshold <= high:
                what = "a distance from 0.5 in (0, 0.5]" if low_noul else "a confidence in (0, 1]"
                raise ValueError(f"review_threshold must be {what}, got {self.review_threshold}")
        return self


class _ElementDef(_Strict):
    questions: dict[str, _QuestionDef]


class _HookCandidateDef(_Strict):
    type: Literal["choice"]
    instructions: str = Field(min_length=1)
    criterion_template: str = Field(min_length=1)

    @model_validator(mode="after")
    def _slot(self) -> _HookCandidateDef:
        if _KEY_SLOT not in self.criterion_template:
            raise ValueError("criterion_template must contain {key}")
        return self


class _UtilityDef(_Strict):
    hook_candidate: _HookCandidateDef | None = None


class _PackFile(_Strict):
    pack: str
    version: int = Field(ge=1)
    frozen: bool = False
    frozen_hash: str | None = None
    injection_note: str = Field(min_length=1)
    option_sets: dict[str, dict[str, _OptionDef]] = Field(default_factory=dict)
    utility: _UtilityDef = Field(default_factory=_UtilityDef)
    elements: dict[str, _ElementDef] = Field(default_factory=dict)


# --- resolved packs ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Question:
    """One resolved question. `jev()` is exactly what goes to Jev."""

    qid: str
    pack: str
    type: str  # choice | noul | score
    instructions: str
    criteria: Mapping[str, str] | tuple[str, ...] | None = None
    review_threshold: float | None = None
    only_if: str | None = None

    def jev(self) -> dict:
        q: dict[str, Any] = {"type": self.type, "instructions": self.instructions}
        if self.criteria is not None:
            q["criteria"] = dict(self.criteria) if isinstance(self.criteria, Mapping) else list(self.criteria)
        return q

    def definition(self) -> dict:
        """Everything that defines the question, for the pack_version hash."""
        return {**self.jev(), "pack": self.pack, "review_threshold": self.review_threshold, "only_if": self.only_if}


@dataclass(frozen=True)
class HookCandidate:
    pack: str
    instructions: str  # injection note already appended
    criterion_template: str

    def question(self, keys: list[str]) -> Question:
        criteria = {k: self.criterion_template.replace(_KEY_SLOT, k) for k in keys}
        return Question(HOOK_CANDIDATE_ID, self.pack, "choice", self.instructions, criteria)

    def definition(self) -> dict:
        return {"pack": self.pack, "instructions": self.instructions, "criterion_template": self.criterion_template}


@dataclass(frozen=True)
class ResolvedPacks:
    names: tuple[str, ...]
    pack_version: str
    elements: Mapping[str, Mapping[str, Question]]
    hook_candidate: HookCandidate | None

    def questions_for(
        self, element: str, payload: Mapping[str, Any], facts: Mapping[str, Any] | None = None
    ) -> dict[str, Question]:
        """The element's questions whose `only_if` condition holds for this payload and facts."""
        questions = self.elements.get(element, {})
        return {qid: q for qid, q in questions.items() if _condition_holds(q.only_if, payload, facts or {})}


def _condition_holds(only_if: str | None, payload: Mapping[str, Any], facts: Mapping[str, Any]) -> bool:
    if only_if is None:
        return True
    source, key = only_if.split(".", 1)
    return bool((payload if source == "payload" else facts).get(key))


def pack_content_hash(data: Mapping[str, Any]) -> str:
    """SHA-256 of a pack file's parsed content, minus `frozen` and `frozen_hash`. Record it as frozen_hash."""
    content = {k: v for k, v in data.items() if k not in _HASH_EXCLUDED}
    return hashlib.sha256(_canonical(content).encode("utf-8")).hexdigest()


def _canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)


class _UniqueKeyLoader(yaml.SafeLoader):
    """SafeLoader that rejects duplicate mapping keys instead of keeping the last one."""


def _construct_unique_mapping(loader: _UniqueKeyLoader, node: yaml.MappingNode, deep: bool = False) -> dict:
    seen = set()
    for key_node, _ in node.value:
        key = loader.construct_object(key_node, deep=deep)
        if key in seen:
            raise yaml.constructor.ConstructorError(
                None, None, f"duplicate key {key!r}", key_node.start_mark
            )
        seen.add(key)
    return loader.construct_mapping(node, deep=deep)


_UniqueKeyLoader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _construct_unique_mapping)


def _read_pack(name: str, packs_dir: Traversable | Path) -> tuple[_PackFile, dict]:
    if not isinstance(name, str) or not _NAME.match(name):
        raise PackError(f"bad pack name {name!r}: use lowercase letters, digits and hyphens")
    path = packs_dir.joinpath(f"{name}.yaml")
    if not path.is_file():
        raise PackError(f"no pack {name!r} in {packs_dir}")
    try:
        data = yaml.load(path.read_text(encoding="utf-8"), Loader=_UniqueKeyLoader)  # noqa: S506 (safe subclass)
    except (yaml.YAMLError, UnicodeDecodeError) as exc:
        raise PackError(f"{path.name}: not valid YAML: {exc}") from None
    if not isinstance(data, dict):
        raise PackError(f"{path.name}: expected a mapping at the top level")
    try:
        pack = _PackFile.model_validate(data)
    except ValidationError as exc:
        problems = "; ".join(
            f"{'.'.join(map(str, e['loc'])) or '(top)'}: {e['msg']}" for e in exc.errors(include_input=False)
        )
        raise PackError(f"{path.name}: {problems}") from None
    if pack.pack != name:
        raise PackError(f"{path.name}: pack is named {pack.pack!r}, expected {name!r}")
    if pack.frozen:
        if not pack.frozen_hash:
            raise PackError(f"{path.name}: frozen packs must record frozen_hash (see pack_content_hash)")
        actual = pack_content_hash(data)
        if actual != pack.frozen_hash:
            raise PackError(
                f"{path.name}: pack {name}@{pack.version} is frozen but its content changed "
                f"(hash {actual[:12]}, recorded {pack.frozen_hash[:12]}). Bump the version instead of editing."
            )
    return pack, data


def _check_id(kind: str, value: str, where: str) -> None:
    if not _ID.match(value):
        raise PackError(f"{where}: bad {kind} {value!r}: use lowercase letters, digits and underscores")


def _with_note(text: str, note: str) -> str:
    return f"{text.strip()}\n\n{note.strip()}"


def _resolve_question(
    qid: str, qdef: _QuestionDef, pack: _PackFile, option_sets: Mapping[str, Mapping[str, _OptionDef]], where: str
) -> dict[str, Question]:
    note = pack.injection_note
    threshold = float(qdef.review_threshold) if qdef.review_threshold is not None else None
    options = None
    if qdef.options_from is not None:
        if qdef.options_from not in option_sets:
            raise PackError(f"{where}: unknown option set {qdef.options_from!r}; known: {sorted(option_sets)}")
        options = dict(option_sets[qdef.options_from])

    if qdef.type == "noul_per_option":
        unknown = sorted(set(qdef.exclude) - set(options))
        if unknown:
            raise PackError(f"{where}: exclude lists options not in {qdef.options_from!r}: {unknown}")
        out = {}
        for option, odef in options.items():
            if option in qdef.exclude:
                continue
            text = qdef.instructions_template.replace(_DEFINITION_SLOT, odef.definition.strip()).replace(
                _EXAMPLE_SLOT, odef.example.strip()
            )
            out[f"{qid}.{option}"] = Question(
                f"{qid}.{option}", pack.pack, "noul", _with_note(text, note), None, threshold, qdef.only_if
            )
        return out

    if not qdef.instructions or not qdef.instructions.strip():
        raise PackError(f"{where}: instructions are required")
    criteria: Mapping[str, str] | tuple[str, ...] | None = None
    if qdef.type == "choice":
        source = options if options is not None else qdef.criteria
        criteria = {option: odef.render() for option, odef in source.items()}
        for option in criteria:
            _check_id("option", option, where)
        if not set(criteria) & FALLBACK_OPTIONS:
            raise PackError(
                f"{where}: a choice needs a fallback option (one of {', '.join(sorted(FALLBACK_OPTIONS))}); "
                f"has {sorted(criteria)}. Add other or unclear."
            )
    elif qdef.type == "score":
        if not qdef.criteria:
            raise PackError(f"{where}: score criteria are required")
        if isinstance(qdef.criteria, list):
            criteria = tuple(qdef.criteria)
        else:
            criteria = {level: odef.render() for level, odef in qdef.criteria.items()}
    return {qid: Question(qid, pack.pack, qdef.type, _with_note(qdef.instructions, note), criteria, threshold, qdef.only_if)}


def load_packs(names: list[str] | tuple[str, ...], packs_dir: Traversable | Path | None = None) -> ResolvedPacks:
    """Resolve packs in order (later option sets override earlier ones). Raises PackError.

    packs_dir defaults to the shipped `adsaudit.question_packs`; pass a folder to load others.
    """
    names = tuple(names)
    if not names:
        raise PackError("no packs given; list at least one, e.g. packs: [core]")
    if len(set(names)) != len(names):
        raise PackError(f"duplicate pack names in {list(names)}")
    packs_dir = PACKS_DIR if packs_dir is None else packs_dir
    packs = [_read_pack(name, packs_dir)[0] for name in names]

    option_sets: dict[str, dict[str, _OptionDef]] = {}
    for pack in packs:
        for set_name, options in pack.option_sets.items():
            _check_id("option set", set_name, f"{pack.pack}.yaml")
            option_sets[set_name] = options

    elements: dict[str, dict[str, Question]] = {}
    owners: dict[str, str] = {HOOK_CANDIDATE_ID: "the hook_candidate utility"}  # qid -> "pack element"
    hook_candidate: HookCandidate | None = None
    for pack in packs:
        if pack.utility.hook_candidate is not None:
            if hook_candidate is not None:
                raise PackError(f"{pack.pack}.yaml: hook_candidate is already defined by {hook_candidate.pack}")
            hc = pack.utility.hook_candidate
            hook_candidate = HookCandidate(pack.pack, _with_note(hc.instructions, pack.injection_note), hc.criterion_template)
        for element, edef in pack.elements.items():
            _check_id("element", element, f"{pack.pack}.yaml")
            target = elements.setdefault(element, {})
            for qid, qdef in edef.questions.items():
                where = f"{pack.pack}.yaml: {element}.{qid}"
                _check_id("question id", qid, where)
                for rid, question in _resolve_question(qid, qdef, pack, option_sets, where).items():
                    # Ids are unique across all elements and packs: `pack` isn't part of the
                    # judgments key, so one id must always mean one question.
                    if rid in owners:
                        raise PackError(f"{where}: question id {rid!r} is already used by {owners[rid]}")
                    owners[rid] = f"{pack.pack} {element}"
                    target[rid] = question

    for element, questions in elements.items():
        if not questions:
            continue
        try:
            validate_questions({qid: q.jev() for qid, q in questions.items()})
        except JevValidationError as exc:
            raise PackError(f"element {element}: {exc}") from None
    if hook_candidate is not None:
        try:
            validate_questions({HOOK_CANDIDATE_ID: hook_candidate.question(["c0", "c1", "c2", "c3"]).jev()})
        except JevValidationError as exc:
            raise PackError(f"hook_candidate: {exc}") from None

    definitions = {
        "packs": [[p.pack, p.version] for p in packs],
        "elements": {e: {qid: q.definition() for qid, q in qs.items()} for e, qs in elements.items()},
        "hook_candidate": hook_candidate.definition() if hook_candidate else None,
    }
    sha8 = hashlib.sha256(_canonical(definitions).encode("utf-8")).hexdigest()[:8]
    pack_version = "+".join(f"{p.pack}@{p.version}" for p in packs) + f"#{sha8}"
    return ResolvedPacks(names, pack_version, elements, hook_candidate)


# --- request builder --------------------------------------------------------------------------


@dataclass(frozen=True)
class JevRequest:
    """One Jev call: one element's state and the questions asked about it.

    kind "hook_candidate": state is {"candidates": {...}} and the only question is the choice.
    needs_hook_choice: the hook's second step; call `with_hook_choice(key)` before sending.
    """

    unit_id: str
    element: str
    state_sha256: str
    state: dict
    questions: Mapping[str, Question]
    kind: Literal["main", "hook_candidate"] = "main"
    needs_hook_choice: bool = False
    candidates: Mapping[str, str] | None = field(default=None, repr=False)

    def jev_questions(self) -> dict:
        return {qid: q.jev() for qid, q in self.questions.items()}

    def with_hook_choice(self, key: str) -> JevRequest:
        """The hook request with the chosen candidate line as its hook_text."""
        if not self.needs_hook_choice or self.candidates is None:
            raise RequestBuildError("this request is not waiting for a hook choice")
        if not isinstance(key, str) or key not in self.candidates:
            raise RequestBuildError(f"hook choice {key!r} is not one of the candidates {sorted(self.candidates)}")
        state = {**self.state, HOOK_FIELD: self.candidates[key]}
        return replace(self, state=state, needs_hook_choice=False, candidates=None)


def _row_value(row: Any, key: str) -> Any:
    return row[key]  # sqlite3.Row or a dict


def _optional_value(row: Any, key: str) -> Any:
    """A column that older databases lack (facts arrives with migration 0003)."""
    try:
        return row[key]
    except (KeyError, IndexError):
        return None


def _parse_facts(raw: str | None, where: str) -> dict:
    if raw is None:
        return {}
    try:
        facts = json.loads(raw)
    except ValueError:
        raise RequestBuildError(f"{where}: facts are not valid JSON") from None
    if not isinstance(facts, dict):
        raise RequestBuildError(f"{where}: facts must be a JSON object")
    return facts


def _parse_candidates(raw: str | None, where: str) -> dict[str, str] | None:
    if raw is None:
        return None
    try:
        candidates = json.loads(raw)
    except ValueError:
        raise RequestBuildError(f"{where}: candidates are not valid JSON") from None
    if not isinstance(candidates, dict) or not candidates:
        raise RequestBuildError(f"{where}: candidates must be a non-empty JSON object")
    for key, text in candidates.items():
        if not _CANDIDATE_KEY.match(key) or not isinstance(text, str) or not text.strip():
            raise RequestBuildError(f"{where}: candidate keys must be c0..c3 with non-empty text, got key {key!r}")
    return candidates


def build_requests(element_row: Any, resolved: ResolvedPacks) -> list[JevRequest]:
    """The Jev requests for one `elements` row, in the order they must run. [] if nothing to ask.

    Raises RequestBuildError for a row that can't be used (bad payload or candidates, no hash).
    """
    unit_id = _row_value(element_row, "unit_id")
    element = _row_value(element_row, "element")
    where = f"{unit_id}/{element}"
    if _row_value(element_row, "skipped_reason"):
        return []
    if element not in resolved.elements:
        return []
    raw = _row_value(element_row, "payload")
    try:
        payload = json.loads(raw) if raw is not None else None
    except ValueError:
        raise RequestBuildError(f"{where}: payload is not valid JSON") from None
    if not isinstance(payload, dict):
        raise RequestBuildError(f"{where}: payload must be a JSON object")
    state_sha = _row_value(element_row, "payload_sha256")
    if not state_sha:
        raise RequestBuildError(f"{where}: payload_sha256 is missing")
    facts = _parse_facts(_optional_value(element_row, "facts"), where)
    questions = resolved.questions_for(element, payload, facts)
    if not questions:
        return []
    main = JevRequest(unit_id, element, state_sha, payload, questions)

    candidates = _parse_candidates(_row_value(element_row, "candidates"), where)
    if element != HOOK_ELEMENT or candidates is None:
        return [main]
    if len(candidates) == 1 or resolved.hook_candidate is None:
        # Nothing to choose between (or no pack defines the choice): use the first line as is.
        return [replace(main, state={**payload, HOOK_FIELD: next(iter(candidates.values()))})]
    keys = list(candidates)
    choose = JevRequest(
        unit_id, element, state_sha, {"candidates": dict(candidates)},
        {HOOK_CANDIDATE_ID: resolved.hook_candidate.question(keys)}, kind="hook_candidate",
    )
    return [choose, replace(main, needs_hook_choice=True, candidates=dict(candidates))]
