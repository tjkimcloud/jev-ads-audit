"""pages: fetch each distinct landing page of the current ads once per run and link ads to it.

Which URLs: the cleaned destination of every current variant (`destination_url_clean`) and
every current carousel card's own link (`card_destination_url`, cleaned here with
`adsaudit.urls.clean_url` and kept only when it differs from its variant's). Lead-gen form
ads (`ads.is_lead_form`) have no landing page: they get a `lead_form` link and nothing is
fetched. Many ads share one clean URL, so each is fetched once.

Per URL, in sorted order:

- already fetched in this run (a `pages` row for this clean_url and run_id): reused, no network.
- else, while fewer than `limit` fetches have been made in this call: fetched with the
  workspace's PageFetcher (`adsaudit.pages.fetch.build_fetcher`; keyless HTTP for now). An
  HTTP-ok page is extracted (`adsaudit.pages.extract.extract_page`) and then classified by its
  content (bot challenge -> blocked, login wall -> gated, no readable text -> error).
- one `pages` row per (clean_url, run): page_id is "page-" + the first 20 hex characters of
  sha256(run_id + newline + clean_url); status, final_url, http_status, redirect_chain, error,
  fetcher, fetched_at and, when there was HTML, the extracted blocks, lines and content_hash.
  `content_changed` compares content_hash with the URL's newest ok row from an earlier run:
  0 unchanged, 1 changed, NULL when there is none or this fetch isn't ok. An unchanged page
  gives the elements stage the same payloads, so their payload_sha256 and current judgments
  stay as they are and judge has nothing new to ask.
- a non-ok page is logged to the failures table (stage "pages", record = page_id; error names
  the host only), outcome as the fetcher decides (see adsaudit.pages.fetch).

Links (`ad_pages`), per current variant: the variant's own link (asset_id NULL) as
`destination`, `lead_form` or `none` (no usable link), plus one `destination` row per carousel
card whose link differs. A destination link points at this run's row for its URL, except that
a fetch `error` in this run keeps the URL's newest earlier non-error row when one exists, so a
passing network problem doesn't throw away a page's judgments. A URL left unfetched by
`limit` keeps whatever link it had. Links a variant no longer has are deleted (they are derived
from the current variant, not observations); rows of variants that stopped being current are
left as they are.

HTTP fetching is free, so no cost rows are written. The stage opens its own transactions, so
don't call it inside `transaction()`.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from dataclasses import dataclass, field

from adsaudit.config.schema import Workspace
from adsaudit.db.connection import transaction
from adsaudit.ops.failures import record_failure
from adsaudit.ops.manifest import utc_now
from adsaudit.pages.extract import PageBlocks, classify, extract_page
from adsaudit.pages.fetch import FetchResult, PageFetcher, build_fetcher
from adsaudit.urls import clean_url

STAGE = "pages"


@dataclass
class PagesReport:
    urls: int = 0  # distinct clean URLs linked from current ads
    fetched: int = 0  # fetches made in this call
    reused: int = 0  # URLs already fetched earlier in this run
    not_fetched: int = 0  # URLs left for later by `limit`
    ok: int = 0
    new: int = 0  # ok pages fetched for the first time
    changed: int = 0  # ok pages whose content_hash differs from the previous fetch
    unchanged: int = 0  # ok pages with the same content_hash as the previous fetch
    not_ok: dict[str, int] = field(default_factory=dict)  # fetched pages per non-ok status
    links_written: int = 0  # ad_pages rows inserted or changed
    links_removed: int = 0
    lead_form: int = 0  # variants linked as lead_form
    no_link: int = 0  # variants without a usable link
    notes: list[str] = field(default_factory=list)

    def summary(self) -> str:
        bad = ", ".join(f"{k} {v}" for k, v in sorted(self.not_ok.items()))
        return (
            f"pages: urls {self.urls}, fetched {self.fetched}, reused {self.reused}, ok {self.ok} "
            f"(new {self.new}, changed {self.changed}, unchanged {self.unchanged})"
            + (f", not ok: {bad}" if bad else "")
            + (f", not fetched (limit) {self.not_fetched}" if self.not_fetched else "")
            + f", links written {self.links_written}, removed {self.links_removed}, "
            f"lead_form {self.lead_form}, no link {self.no_link}"
        )


@dataclass(frozen=True)
class _Link:
    variant_id: str
    record_id: str
    asset_id: str | None
    link_kind: str  # destination | lead_form | none
    url: str | None


def page_id_for(run_id: str, url: str) -> str:
    return "page-" + hashlib.sha256(f"{run_id}\n{url}".encode()).hexdigest()[:20]


def _desired_links(conn: sqlite3.Connection) -> dict[str, list[_Link]]:
    cards: dict[str, list[tuple[str, str]]] = {}
    for r in conn.execute(
        "SELECT asset_id, variant_id, card_destination_url FROM current_assets "
        "WHERE card_destination_url IS NOT NULL ORDER BY variant_id, position, asset_id"
    ):
        url = clean_url(r["card_destination_url"])
        if url:
            cards.setdefault(r["variant_id"], []).append((r["asset_id"], url))
    links: dict[str, list[_Link]] = {}
    for v in conn.execute(
        "SELECT v.variant_id, v.record_id, v.destination_url_clean, a.is_lead_form "
        "FROM current_variants v JOIN ads a ON a.record_id = v.record_id ORDER BY v.variant_id"
    ):
        vid, rid = v["variant_id"], v["record_id"]
        if v["is_lead_form"]:
            links[vid] = [_Link(vid, rid, None, "lead_form", None)]
            continue
        own = v["destination_url_clean"]
        out = [_Link(vid, rid, None, "destination", own)] if own else []
        out += [_Link(vid, rid, aid, "destination", url) for aid, url in cards.get(vid, []) if url != own]
        links[vid] = out or [_Link(vid, rid, None, "none", None)]
    return links


def _previous_ok_hash(conn: sqlite3.Connection, url: str, run_id: str) -> str | None:
    row = conn.execute(
        "SELECT content_hash FROM pages WHERE clean_url = ? AND run_id IS NOT ? AND status = 'ok' "
        "AND content_hash IS NOT NULL ORDER BY fetched_at DESC, rowid DESC LIMIT 1",
        (url, run_id),
    ).fetchone()
    return row["content_hash"] if row else None


def _dumps(value) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _fetch_one(fetcher: PageFetcher, url: str) -> FetchResult:
    try:
        return fetcher.fetch(url)
    except Exception as e:  # noqa: BLE001 - a fetcher bug must not stop the stage; never echo the URL
        return FetchResult("error", error=f"fetch failed ({type(e).__name__})", outcome="skipped")


def _store_page(conn, run_id: str, fetcher: PageFetcher, url: str, result: FetchResult, report: PagesReport) -> None:
    status, error = result.status, result.error
    outcome = result.outcome or "marked_missing"
    blocks: PageBlocks | None = None
    if result.status == "ok" and result.html is not None:
        blocks = extract_page(result.html)
        status, reason = classify(blocks, result.final_url, url)
        if status != "ok":
            error, outcome = reason, "marked_missing"
    changed = None
    if status == "ok" and blocks is not None:
        previous = _previous_ok_hash(conn, url, run_id)
        report.ok += 1
        if previous is None:
            report.new += 1
        else:
            changed = int(previous != blocks.content_hash)
            if changed:
                report.changed += 1
            else:
                report.unchanged += 1
    else:
        report.not_ok[status] = report.not_ok.get(status, 0) + 1
    page_id = page_id_for(run_id, url)
    b = blocks or PageBlocks()
    with transaction(conn):
        conn.execute(
            "INSERT INTO pages (page_id, run_id, clean_url, final_url, status, fetched_at, title, h1, hero_text, "
            "ctas, forms, proof_blocks, pricing_present, content_hash, tags_found, fetcher, http_status, "
            "redirect_chain, error, lines, content_changed) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                page_id, run_id, url, result.final_url, status, utc_now(), b.title, b.h1, b.hero_text,
                _dumps(list(b.ctas)) if blocks else None, _dumps(list(b.forms)) if blocks else None,
                _dumps(list(b.proof_blocks)) if blocks else None, int(b.pricing_present) if blocks else None,
                b.content_hash, _dumps(list(b.tags_found)) if blocks else None, getattr(fetcher, "name", None),
                result.http_status, _dumps(list(result.redirects)), error if status != "ok" else None,
                _dumps(list(b.lines)) if blocks else None, changed,
            ),
        )
        if status != "ok":
            record_failure(conn, run_id, STAGE, error or status, outcome, record=page_id)


def _page_for(conn: sqlite3.Connection, url: str, run_id: str) -> str | None:
    """The page row a link to `url` should point at (see the module docstring), or None."""
    row = conn.execute("SELECT page_id, status FROM pages WHERE clean_url = ? AND run_id = ?", (url, run_id)).fetchone()
    if row is None:
        return None
    if row["status"] == "error":
        earlier = conn.execute(
            "SELECT page_id FROM pages WHERE clean_url = ? AND run_id IS NOT ? AND status != 'error' "
            "ORDER BY fetched_at DESC, rowid DESC LIMIT 1",
            (url, run_id),
        ).fetchone()
        if earlier:
            return earlier["page_id"]
    return row["page_id"]


def _write_links(conn: sqlite3.Connection, run_id: str, links: dict[str, list[_Link]], report: PagesReport) -> None:
    pages: dict[str, str | None] = {}
    with transaction(conn):
        for vid, wanted in links.items():
            existing = {
                (r["link_kind"], r["asset_id"] or ""): r
                for r in conn.execute(
                    "SELECT ad_page_id, record_id, asset_id, page_id, link_kind FROM ad_pages WHERE variant_id = ?", (vid,)
                )
            }
            keys = {(lk.link_kind, lk.asset_id or "") for lk in wanted}
            for key, r in existing.items():
                if key not in keys:
                    conn.execute("DELETE FROM ad_pages WHERE ad_page_id = ?", (r["ad_page_id"],))
                    report.links_removed += 1
            for lk in wanted:
                if lk.link_kind == "lead_form":
                    report.lead_form += 1
                elif lk.link_kind == "none":
                    report.no_link += 1
                page_id = None
                if lk.url is not None:
                    if lk.url not in pages:
                        pages[lk.url] = _page_for(conn, lk.url, run_id)
                    page_id = pages[lk.url]
                    if page_id is None:
                        continue  # not fetched yet (limit): keep the old link, if any
                old = existing.get((lk.link_kind, lk.asset_id or ""))
                if old is None:
                    conn.execute(
                        "INSERT INTO ad_pages (record_id, variant_id, asset_id, page_id, link_kind) VALUES (?, ?, ?, ?, ?)",
                        (lk.record_id, vid, lk.asset_id, page_id, lk.link_kind),
                    )
                    report.links_written += 1
                elif old["page_id"] != page_id or old["record_id"] != lk.record_id:
                    conn.execute(
                        "UPDATE ad_pages SET page_id = ?, record_id = ? WHERE ad_page_id = ?",
                        (page_id, lk.record_id, old["ad_page_id"]),
                    )
                    report.links_written += 1


def fetch_pages(
    conn: sqlite3.Connection,
    ws: Workspace,
    run_id: str,
    fetcher: PageFetcher | None = None,
    *,
    limit: int | None = None,
) -> PagesReport:
    """Fetch, store and link the current ads' landing pages. See the module docstring."""
    report = PagesReport()
    if fetcher is None:
        fetcher, note = build_fetcher(ws)
        if note:
            report.notes.append(note)
    links = _desired_links(conn)
    urls = sorted({lk.url for wanted in links.values() for lk in wanted if lk.url})
    report.urls = len(urls)
    for url in urls:
        if conn.execute("SELECT 1 FROM pages WHERE clean_url = ? AND run_id = ?", (url, run_id)).fetchone():
            report.reused += 1
            continue
        if limit is not None and report.fetched >= limit:
            report.not_fetched += 1
            continue
        report.fetched += 1
        _store_page(conn, run_id, fetcher, url, _fetch_one(fetcher, url), report)
    _write_links(conn, run_id, links, report)
    return report
