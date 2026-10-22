"""resolve: confirm each brand's advertiser IDs by eye and mark them `verified: true` in workspace.yaml.

Collection only uses verified IDs, so a mistyped ID can't spend money on the wrong advertiser.
For every unverified ID (or every ID with all_ids=True) it prints the public library page to
check, asks y/n, and writes `verified: true` back into workspace.yaml in place: only that one
value changes (or `verified: true` is added to that ID's mapping), so comments, order and
formatting survive. The edited file is validated before it replaces the old one.

TODO (needs provider keys): the automatic half of the spec's resolve step, i.e. searching each
library by brand name and proposing candidate IDs with sample ads.
"""

from __future__ import annotations

import os
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import yaml

from adsaudit.config.loader import load_workspace
from adsaudit.config.schema import Channel, PlatformId, Workspace
from adsaudit.errors import UserError


def library_url(channel: Channel | str, pid: PlatformId) -> str | None:
    """The public page where a person can check this ID, or None (ChatGPT has no library)."""
    from adsaudit.sources import apify_google, apify_linkedin, apify_meta

    channel = Channel(channel)
    if channel == Channel.LINKEDIN:
        return apify_linkedin.library_url(pid)
    if channel == Channel.META:
        return apify_meta.library_url(pid)
    if channel == Channel.GOOGLE:
        return apify_google.library_url(pid)
    return None


def _value(mapping: yaml.MappingNode, key: str) -> yaml.Node | None:
    for k, v in mapping.value:
        if isinstance(k, yaml.ScalarNode) and k.value == key:
            return v
    return None


def set_verified(text: str, brand: str, channel: str, pid: str) -> str:
    """workspace.yaml text with brands[name=brand].ids[channel][id=pid].verified set to true."""
    root = yaml.compose(text)
    brands = _value(root, "brands") if isinstance(root, yaml.MappingNode) else None
    target = None
    for node in brands.value if isinstance(brands, yaml.SequenceNode) else []:
        name = _value(node, "name") if isinstance(node, yaml.MappingNode) else None
        if not isinstance(name, yaml.ScalarNode) or name.value != brand:
            continue
        ids = _value(node, "ids")
        listed = _value(ids, channel) if isinstance(ids, yaml.MappingNode) else None
        for entry in listed.value if isinstance(listed, yaml.SequenceNode) else []:
            id_node = _value(entry, "id") if isinstance(entry, yaml.MappingNode) else None
            if isinstance(id_node, yaml.ScalarNode) and id_node.value == pid:
                target = entry
                break
    if target is None:
        raise UserError(f"{brand} / {channel} / {pid} not found in workspace.yaml")
    current = _value(target, "verified")
    if current is not None:
        start, end = current.start_mark.index, current.end_mark.index
        return text[:start] + "true" + text[end:]
    if target.flow_style:
        close = target.end_mark.index - 1  # the closing brace
        if text[close] != "}":
            raise UserError(f"can't edit {brand} / {channel} / {pid} in place; set verified: true by hand")
        return text[:close].rstrip() + ", verified: true" + text[close:]
    column = target.value[0][0].start_mark.column
    end = target.value[-1][1].end_mark.index
    line_end = text.find("\n", end)
    line_end = len(text) if line_end == -1 else line_end
    return text[:line_end] + "\n" + " " * column + "verified: true" + text[line_end:]


def _write_checked(path: Path, text: str) -> None:
    """Replace workspace.yaml with text, but only if it still loads as a valid workspace."""
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".workspace-", suffix=".yaml")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as f:
            f.write(text)
        check_dir = Path(tempfile.mkdtemp(dir=path.parent, prefix=".check-"))
        try:
            (check_dir / "workspace.yaml").write_text(text, encoding="utf-8")
            load_workspace(check_dir)
        finally:
            (check_dir / "workspace.yaml").unlink(missing_ok=True)
            check_dir.rmdir()
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


@dataclass
class ResolveReport:
    confirmed: list[str]
    declined: list[str]
    no_library: list[str]


def resolve_ids(
    root: Path,
    ws: Workspace,
    *,
    ask: Callable[[str], bool],
    out: Callable[[str], None],
    brands: list[str] | None = None,
    channels: list[str] | None = None,
    all_ids: bool = False,
) -> ResolveReport:
    path = Path(root) / "workspace.yaml"
    report = ResolveReport([], [], [])
    for brand in ws.brands:
        if brands is not None and brand.name not in brands:
            continue
        for channel, ids in brand.ids.items():
            if channels is not None and channel.value not in channels:
                continue
            for pid in ids:
                if pid.verified and not all_ids:
                    continue
                label = f"{brand.name} / {channel.value} / {pid.id} ({pid.kind})"
                url = library_url(channel, pid)
                if url is None:
                    report.no_library.append(label)
                    out(f"{label}: no public library to check; set verified: true by hand once confirmed")
                    continue
                out(label)
                out(f"  check: {url}")
                if not ask(f"Are these {brand.name}'s ads?"):
                    report.declined.append(label)
                    continue
                if not pid.verified:
                    text = path.read_text(encoding="utf-8")
                    _write_checked(path, set_verified(text, brand.name, channel.value, pid.id))
                report.confirmed.append(label)
    out(f"resolve: {len(report.confirmed)} confirmed, {len(report.declined)} not confirmed, "
        f"{len(report.no_library)} without a library")
    return report
