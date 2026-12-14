#!/usr/bin/env python3
"""
PlanFind — 'getApplications' platform family scraper.

Built 2026-08-17 from real, live evidence gathered directly through a
user's browser DevTools session — real Network tab captures, real
Console fetch() tests, not assumed. Covers 4 councils on one shared
platform: Liverpool, Warrington, Newcastle, Blackburn with Darwen. See
getapplications_councils.py for the council list and confirmed base
URLs.

ARCHITECTURE — REVISED 2026-08-17, after the first two real production
runs. CORRECTION to an earlier assumption in this file: the previous
version of this scraper used plain httpx with no browser at all,
reasoning that the earlier Playwright-vs-httpx WAF test (which found
identical blocks from ubuntu-latest, resolved by switching to the UK
runner) proved a browser wasn't needed here. That reasoning was wrong —
every single test that ever confirmed this endpoint working (the real
DevTools Console fetch() test, and the Playwright-based recon run) ALSO
had a real browser already open and already past a SEPARATE challenge
that was never isolated as its own variable. Real evidence from this
scraper's first two production runs (both zero results, no errors,
every response looking superficially fine) revealed what that separate
layer actually is: an AWS WAF JAVASCRIPT CHALLENGE
(window.awsWafCookieDomainList, window.gokuProps present in the real
response body) — a bot-detection mechanism that requires a real JS
engine to execute a challenge script before real content is released.
A plain httpx client cannot pass this under any combination of headers
or cookies; it fundamentally requires JavaScript execution.

So this platform has (at least) TWO separate protective layers,
confirmed as genuinely distinct:
  1. An IP/datacenter-range block (the "Error IDX002" page seen during
     recon) — solved by running from the UK runner, unrelated to
     browser vs non-browser.
  2. An AWS WAF JS challenge — solved only by a real browser actually
     executing JavaScript, regardless of which network it runs from.

CURRENT REAL DESIGN: one Playwright browser page per council, used ONCE
to load the real search page (letting the browser solve the WAF
challenge exactly the way any normal page load would — no special
handling needed, Playwright does this automatically). Every subsequent
weekly-list search and detail-page recheck for that council then runs
as a real fetch() call EXECUTED INSIDE that same already-challenge-
passed page via page.evaluate() — this is a direct, mechanical
replication of the real, confirmed-working DevTools Console test
earlier in this project's development, just automated. This keeps the
per-request overhead close to the original lightweight httpx design
(no repeated full page navigations, no simulated clicks) while still
genuinely solving the WAF challenge via a real browser, which a bare
HTTP client structurally cannot do.


HONEST LIMITATIONS in this v1, worth remembering:
  - CAPTCHA CONFIRMED on the separate "Determined" weekly list
    (fa=getDeterminedWeeklyList) — real evidence: a Console fetch()
    test against it returned a captcha-main-container in the response,
    while the SAME test against getReceivedWeeklyList came back
    completely clean. This is a genuine, deliberate platform
    restriction, not something worth trying to automate past (same
    call already made for Preston's CAPTCHA in the bespoke-scrapers-
    needed list). Consequence: this scraper CANNOT get decided-outcome
    data from the Determined list at all.
  - Decided-outcome data instead comes from a pending-recheck pass —
    same architecture as idox_scraper.py's pending_recheck, adapted for
    this platform's different shape. Every application is saved with
    council_url pointing at its real individual detail page (the URL
    itself encodes the platform's internal numeric id, which our own
    schema has no separate column for — reusing council_url avoids
    needing a schema change). A bounded batch of previously-pending
    applications gets their detail page re-fetched each run and their
    real Decision field checked directly.
  - NO CONFIRMED PAGINATION on the weekly list — recon found no
    pagination links via keyword search, and a direct user check found
    no visible "next page" control either. A week with more
    applications than fit on one response could be silently
    incomplete. Worth watching (a per-run count that suspiciously caps
    at a round number, e.g. always exactly 50, would be the tell) but
    not confirmed to actually happen yet.
  - The weekly list's real table markup was NEVER directly inspected
    (recon's regex-based link search found the real detail links, but
    no human confirmed the exact table/column HTML structure). This
    scraper's row parser is built defensively — finds every real
    fa=getApplication&id=N link, then infers each field's value from
    the surrounding table row using the header row's real text (mapped
    by keyword, not fixed column position, so it stays correct even if
    column order differs slightly between the 4 councils). A real
    diagnostic prints the actual header/first-row text ONCE per run if
    parsing produces suspiciously empty results, so a genuine mismatch
    surfaces immediately rather than silently returning nothing forever
    — same discipline as every RESULTS CONTAINER/FIELD diagnostic
    elsewhere in this project.
  - submitted_date is set to the Monday of the week each application
    was FOUND in (real evidence — from the weekly list's own real
    "week" parameter), not necessarily the exact day it was received.
    The weekly list's real per-row structure was never confirmed to
    contain an explicit per-application date at all (see the row-parse
    limitation above) — week-level precision is what's confirmed
    available, genuinely more accurate than defaulting to today's date,
    but coarser than Idox's day-level submitted_date.
  - Application Status (e.g. "Consultation/Publicity", seen in real
    recon evidence) is a WORKFLOW STAGE, not a decision outcome —
    deliberately NOT used to set this project's own `status` field.
    Only the detail page's real `Decision` field (Approved/Refused/
    Granted/etc., confirmed to exist as a distinct field from
    Application Status) is used for that, matching how every other
    scraper in this project defines status. A newly-scraped application
    with no Decision yet defaults to "pending" — self-consistent, same
    reasoning as civica_scraper.py's documented status default.
"""
import asyncio
import os
import re
import sys
import time
from datetime import date, datetime, timedelta, timezone
from typing import Optional
from urllib.parse import urljoin, parse_qs, urlparse

import httpx
from bs4 import BeautifulSoup
from playwright.async_api import async_playwright, Browser, TimeoutError as PlaywrightTimeout

BROWSER_ARGS = ["--no-sandbox", "--disable-dev-shm-usage"]
CONTEXT_OPTIONS = {
    "user_agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    ),
    "viewport": {"width": 1280, "height": 900},
    "locale": "en-GB",
    "ignore_https_errors": True,
}

# 2026-12-14: since 2026-12-04 every one of these portals answers HTTP 403 to the runner's own address (a DigitalOcean datacentre
# address) before any page loads. GA_PROXY_URLS (comma list of http://user:pass@host:port, the same Webshare proxies the Idox HTTP
# scraper uses) sends the browser through a UK proxy instead. Each council sticks to one proxy (its id picks it). Unset = direct, as before.
from urllib.parse import urlparse as _urlparse
GA_PROXIES = [x.strip() for x in os.environ.get("GA_PROXY_URLS", "").split(",") if x.strip()]


GA_BAD: set = set()   # proxy positions that were refused (HTTP 403/405) by these portals this run; skipped for later councils


def _proxy_index(council_id: int, shift: int = 0) -> int:
    n = len(GA_PROXIES)
    good = [i for i in range(n) if i not in GA_BAD] or list(range(n))
    return good[(council_id + shift) % len(good)]


def _proxy_for(council_id: int, shift: int = 0):
    if not GA_PROXIES:
        return None
    u = _urlparse(GA_PROXIES[_proxy_index(council_id, shift)])
    d = {"server": f"{u.scheme or 'http'}://{u.hostname}:{u.port}"}
    if u.username:
        d["username"] = u.username
        d["password"] = u.password or ""
    return d


def _ctx_options(council_id: int, shift: int = 0) -> dict:
    opts = dict(CONTEXT_OPTIONS)
    px = _proxy_for(council_id, shift)
    if px:
        opts["proxy"] = px
    return opts


# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------
SUPABASE_URL = os.environ.get("SUPABASE_URL", "")
SUPABASE_KEY = os.environ.get("SUPABASE_KEY", "")
MAX_MINUTES  = int(os.environ.get("MAX_MINUTES", "20"))
CONCURRENCY  = int(os.environ.get("CONCURRENCY", "2"))
WEEKS_BACK   = int(os.environ.get("WEEKS_BACK", "2"))   # current week's Monday
                                                            # + this many previous
                                                            # Mondays
RECHECK_LIMIT = int(os.environ.get("RECHECK_LIMIT", "100"))  # bounded detail-page
                                                                # revisits per run —
                                                                # each is a separate
                                                                # real HTTP request,
                                                                # keep this modest
DRY_RUN = os.environ.get("DRY_RUN", "0") == "1"     # read everything, write nothing
ONLY = [x.strip().lower() for x in os.environ.get("ONLY", "").split(",") if x.strip()]   # council-name fragments, e.g. "gwynedd,ceredigion"
_DRY_SHOWN = {"n": 0}
COUNCIL_DELAY_SECONDS = int(os.environ.get("COUNCIL_DELAY_SECONDS", "60"))  # REAL FIX
    # (2026-09-10, round 2) — real evidence from the 45s version's first
    # production run: Newcastle and Blackburn with Darwen both fully
    # recovered (0/3 weeks -> 3/3), and Warrington partially recovered —
    # its first 2 weeks still failed, but its 3rd week succeeded purely
    # from more cumulative time having passed since Liverpool's own
    # request burst. That self-healing WITHIN one run is itself real
    # evidence the cooldown window sits somewhat above 45s. Raised to
    # 60s to give Warrington's earlier weeks the same room its 3rd week
    # already got. NOTE: this real change genuinely eats into the time
    # budget (13 councils x 60s = 13 minutes of pure waiting, on top of
    # real per-council work) — MAX_MINUTES was raised alongside this in
    # scrape.yml specifically so this doesn't just trade "blocked
    # councils" for "time-budget-skipped councils" instead.

START_TIME = time.monotonic()


def elapsed_minutes() -> float:
    return (time.monotonic() - START_TIME) / 60


def should_stop() -> bool:
    return elapsed_minutes() >= MAX_MINUTES - 2


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def _mondays_back(n: int) -> list[date]:
    """Real Mondays going back n weeks INCLUSIVE of the current week's
    Monday — CONFIRMED real format needed is DD-MM-YYYY, a real Monday
    date, not just any day in the target week (unconfirmed whether a
    non-Monday date would also work; using the confirmed-safe value)."""
    today = date.today()
    this_monday = today - timedelta(days=today.weekday())
    return [this_monday - timedelta(weeks=i) for i in range(n + 1)]


def _normalise_status(s: str) -> str:
    """Reused directly from idox_scraper.py's proven logic — but here
    it's applied ONLY to the detail page's real Decision field, never
    to Application Status (a workflow stage, not an outcome — see
    module docstring)."""
    if not s:
        return "pending"
    s = s.lower()
    if any(x in s for x in ("approv", "grant", "permit", "allow", "no objection")):
        return "approved"
    if any(x in s for x in ("refus", "reject", "dismiss", "not permit")):
        return "refused"
    if "withdraw" in s:
        return "withdrawn"
    return "pending"


def _extract_postcode(text: str) -> Optional[str]:
    if not text:
        return None
    m = re.search(r"\b([A-Z]{1,2}\d{1,2}[A-Z]?\s?\d[A-Z]{2})\b", text.upper())
    return m.group(1) if m else None


def _parse_uk_date(s: str) -> Optional[str]:
    """Detail page dates observed in real recon evidence as DD-MM-YYYY
    (e.g. '16-08-2026')."""
    if not s:
        return None
    s = s.strip()
    for fmt in ("%d-%m-%Y", "%d/%m/%Y", "%Y-%m-%d"):
        try:
            return datetime.strptime(s, fmt).date().isoformat()
        except ValueError:
            continue
    return None


def _extract_id_from_url(url: str) -> Optional[str]:
    try:
        qs = parse_qs(urlparse(url).query)
        ids = qs.get("id")
        return ids[0] if ids else None
    except Exception:
        return None


_ROW_PARSE_DIAGNOSED: set[str] = set()


def _diagnose_row_parse(council_name: str, header_cells: list[str], sample_row: list[str]):
    """Real evidence, once per council per run — if row parsing is
    producing suspiciously empty results, print the ACTUAL header/row
    text found so a genuine markup mismatch is immediately visible
    rather than silently returning nothing forever. Same discipline as
    idox_scraper.py's RESULTS CONTAINER/FIELD diagnostics."""
    if council_name in _ROW_PARSE_DIAGNOSED:
        return
    _ROW_PARSE_DIAGNOSED.add(council_name)
    print(f"    [{council_name}] ROW PARSE DIAGNOSTIC: real header cells found: "
          f"{header_cells!r}")
    print(f"    [{council_name}] ROW PARSE DIAGNOSTIC: real first-row cells found: "
          f"{sample_row!r}")


# Keyword map: our field name -> substrings that might appear in this
# platform's real column headers. Matched case-insensitively. Not
# confirmed exact — see module docstring's honest-limitations section.
_HEADER_KEYWORDS = {
    "reference":   ["application"],
    "address":     ["location", "address", "site"],
    "description": ["proposal", "description"],
    "ward":        ["ward"],
    "parish":      ["community", "parish"],
}


_EMPTY_RESPONSE_DIAGNOSED: set[str] = set()

# ADDED 2026-11-11 — vendor outage guard. On 2026-11-11 the platform vendor
# shipped a broken page template ("Syntax error in template .../header.tpl")
# that every getApplications council served for a while. The old code treated
# each council as merely "empty", waited out three 30-second form timeouts per
# council plus the 60-second pacing delay, and burned the whole 54-minute budget
# saving nothing. Now: recognise that exact error page, stop reading further
# weeks for that council, and after VENDOR_ERROR_STOP_AFTER councils in a row
# show it, skip the rest of the run quickly. Not a failure of ours, so the run
# stays green and prints an info line.
VENDOR_ERROR_STOP_AFTER = int(os.environ.get("VENDOR_ERROR_STOP_AFTER", "2"))
_vendor_error_streak = 0
_platform_down = False


def _is_vendor_error(html: str) -> bool:
    if not html or len(html) > 4000:
        return False
    return ("An error occurred" in html
            and ("Syntax error in template" in html or "council-direct/templates" in html))


def _diagnose_empty_response(council_name: str, week_str: str, html: str):
    """Real evidence, once per council per run — a week with ZERO
    fa=getApplication links found could genuinely mean no applications
    that week, or could mean we got served a different/blocked/empty
    page despite a 200 status. Print enough of the real response to
    tell the difference, rather than silently treating both cases the
    same way forever."""
    if council_name in _EMPTY_RESPONSE_DIAGNOSED:
        return
    _EMPTY_RESPONSE_DIAGNOSED.add(council_name)
    low = html.lower()
    print(f"    [{council_name}] EMPTY RESPONSE DIAGNOSTIC (week {week_str}): "
          f"0 real application links found. Response length: {len(html)} chars. "
          f"First 500 chars: {html[:500]!r}")
    # 2026-10-11: the 500-char head is always the same template boilerplate and
    # tells nothing. These flags say WHY the list is empty.
    print(f"    [{council_name}] EMPTY-PAGE FLAGS: "
          f"captcha_container={'captcha-main-container' in low} "
          f"captcha_word={'captcha' in low} "
          f"aws_waf={'gokuprops' in low or 'awswafcookie' in low} "
          f"tables={low.count('<table')} "
          f"getApplication_mentions={low.count('getapplication')} "
          f"no_results_text={'no applications' in low or 'no results' in low or 'no records' in low}")
    try:
        body = BeautifulSoup(html, "html.parser").find(id="main")
        txt = body.get_text(" ", strip=True) if body else ""
        print(f"    [{council_name}] EMPTY-PAGE MAIN TEXT (first 600 chars): {txt[:600]!r}")
    except Exception:
        pass


def _parse_weekly_list(html: str, base_url: str, council_name: str,
                        week_str: str = "") -> list[dict]:
    soup = BeautifulSoup(html, "html.parser")
    apps = []

    # 2026-10-11: widened. The old test only matched <a href="...fa=getApplication&id=">.
    # A template change could move the link into onclick/data-* attributes or
    # change the separator, and the scraper would silently find nothing.
    _link_re = re.compile(r"fa=getApplication(?:&(?:amp;)?|&amp;|\?|;)?[^\"'\s>]*?\bid=\d+", re.I)
    detail_links = []
    for tag in soup.find_all(True):
        for attr in ("href", "onclick", "data-href", "data-url", "data-link"):
            v = tag.get(attr)
            if v and "getApplication" in v and "getApplications" not in v.replace("getApplication&", "") \
                    and _link_re.search(v):
                m = _link_re.search(v)
                # normalise so the rest of the function sees a normal href
                tag["href"] = "index.html?" + m.group(0).replace("&amp;", "&")
                detail_links.append(tag)
                break
    if not detail_links:
        _diagnose_empty_response(council_name, week_str, html)
        return apps

    for link in detail_links:
        href = link.get("href", "")
        app_id = _extract_id_from_url(href.replace("&amp;", "&"))
        if not app_id:
            continue

        row = link.find_parent("tr")
        cell_texts: list[str] = []
        header_texts: list[str] = []

        if row is not None:
            cells = row.find_all("td")
            cell_texts = [c.get_text(" ", strip=True) for c in cells]

            table = row.find_parent("table")
            if table is not None:
                header_row = table.find("tr")
                if header_row is not None:
                    header_cells = header_row.find_all(["th", "td"])
                    header_texts = [h.get_text(" ", strip=True) for h in header_cells]

        # Build a field dict via keyword-matched header position when
        # possible; fall back to positional guessing only as a last
        # resort, and always keep the raw cell texts too so nothing is
        # silently lost if the mapping is wrong.
        field = {"id": app_id, "council_url": f"{base_url.rstrip('/')}/planning/index.html?fa=getApplication&id={app_id}"}
        matched_any = False
        if header_texts and cell_texts and len(header_texts) == len(cell_texts):
            lower_headers = [h.lower() for h in header_texts]
            for our_field, keywords in _HEADER_KEYWORDS.items():
                for i, h in enumerate(lower_headers):
                    if any(k in h for k in keywords):
                        field[our_field] = cell_texts[i]
                        matched_any = True
                        break

        if not matched_any:
            _diagnose_row_parse(council_name, header_texts, cell_texts)
            # Best-effort positional fallback — real screenshots showed
            # Application | Location Details | Proposal | Ward |
            # Community as the first 5 real columns, in that order.
            if len(cell_texts) >= 5:
                field.setdefault("reference", cell_texts[0])
                field.setdefault("address", cell_texts[1])
                field.setdefault("description", cell_texts[2])
                field.setdefault("ward", cell_texts[3])
                field.setdefault("parish", cell_texts[4])

        if field.get("reference"):
            apps.append(field)

    return apps


_DETAIL_LABELS = [
    "Application Reference Number", "Application Type", "Proposal",
    "Applicant", "Location", "Grid Reference", "Ward",
    "Parish / Community", "Officer", "Decision Level",
    "Application Status", "Received Date", "Valid Date", "Expiry Date",
    "Extension Of Time", "Extension Of Time Due Date",
    "Planning Performance Agreement", "Planning Performance Agreement Due Date",
    "Proposed Committee Date", "Actual Committee Date",
    "Decision Issued Date", "Decision", "Appeal Reference",
    "Appeal Status", "Appeal External Decision", "Appeal External Decision Date",
]
_LABEL_PATTERN = "|".join(re.escape(l).replace(r"\ /\ ", r"\s*/\s*") for l in _DETAIL_LABELS)
_DETAIL_LABEL_RE = re.compile(
    rf"({_LABEL_PATTERN})\s*:\s*(.*?)(?=(?:{_LABEL_PATTERN})\s*:|\Z)",
    re.DOTALL,
)


def _parse_detail_page(html: str) -> dict:
    """Real field labels confirmed directly from a real screenshot of a
    live detail page. HTML tag structure NOT confirmed (the exact
    element wrapping each label/value pair) — parses the page's visible
    text generically via a label:value regex instead of relying on
    unconfirmed CSS selectors, so it survives minor markup differences
    across the 4 councils."""
    soup = BeautifulSoup(html, "html.parser")
    text = soup.get_text("\n", strip=True)
    text = re.sub(r"(:)\s*\n\s*", r"\1 ", text)

    fields = {}
    for m in _DETAIL_LABEL_RE.finditer(text):
        label = m.group(1).strip()
        value = m.group(2).strip()
        fields[label] = value
    return fields


# ---------------------------------------------------------------------------
# Gwynedd / Ceredigion: detail pages answer 403 to a GET or a navigation, but a POST (fa=getApplication&id=N) sent from
# inside a page that has already opened the search page returns the full application page (confirmed by recon 2026-11-03).
# ---------------------------------------------------------------------------
POST_DETAIL_COUNCILS = {"Gwynedd Council", "Ceredigion County Council"}
RECHECK_ORDER = os.environ.get("RECHECK_ORDER", "oldest")   # "oldest" (default) or "random"
RECHECK_DELAY = float(os.environ.get("RECHECK_DELAY", "4"))
_FETCH_POST_JS = """async ({u, body}) => {
    const r = await fetch(u, {method: 'POST', headers: {'Content-Type': 'application/x-www-form-urlencoded'},
                              body: body, credentials: 'same-origin'});
    return {status: r.status, text: await r.text()};
}"""


def _welsh_outcome(fields: dict):
    """(status, decision_date, label) when the application has been decided, else None."""
    issued = _parse_uk_date(fields.get("Decision Issued Date", ""))
    raw = (fields.get("Decision") or "").strip()
    first = next((l.strip() for l in raw.split("\n") if l.strip()), "")
    if first.lower().startswith("consultation end date"):
        first = ""
    app_status = (fields.get("Application Status") or "").strip().lower()
    if "withdraw" in app_status or "withdraw" in first.lower():
        return "withdrawn", issued, first or "Withdrawn"
    if not issued and not first and app_status != "decision issued":
        return None
    low = first.lower()
    if "partial" in low:
        return "closed", issued, first
    if any(x in low for x in ("refus", "reject", "dismiss", "not permit", "not approved", "not granted", "not discharged", "not lawful")):
        return "refused", issued, first
    if any(x in low for x in ("approv", "grant", "permit", "allow", "no objection", "discharged", "not required", "lawful", "split", "consent")):
        return "approved", issued, first
    if issued or app_status == "decision issued":
        return "closed", issued, first or "(no decision text)"
    return None


# ---------------------------------------------------------------------------
# Supabase REST API — identical to every other scraper in this project
# ---------------------------------------------------------------------------
def _h():
    return {
        "apikey":        SUPABASE_KEY,
        "Authorization": f"Bearer {SUPABASE_KEY}",
        "Content-Type":  "application/json",
    }


async def _supa_get(table: str, **params) -> list:
    async with httpx.AsyncClient(timeout=20) as c:
        r = await c.get(f"{SUPABASE_URL}/rest/v1/{table}", params=params, headers=_h())
        r.raise_for_status()
        return r.json()


async def _supa_upsert(records: list) -> bool:
    """PostgREST needs every row in one request to carry the same keys: full application rows and decision-only
    updates are therefore posted as separate groups."""
    groups: dict = {}
    for rec in records:
        groups.setdefault(tuple(sorted(rec)), []).append(rec)
    ok = True
    for rows in groups.values():
        if not await _supa_upsert_group(rows):
            ok = False
    return ok


async def _supa_upsert_group(records: list) -> bool:
    if DRY_RUN:
        from collections import Counter
        print(f"    DRY RUN: would save {len(records)} records; status {dict(Counter(r.get('status') for r in records))}")
        for r in records[:2] if _DRY_SHOWN["n"] < 6 else []:
            _DRY_SHOWN["n"] += 1
            print(f"      sample: {r.get('reference')} | {r.get('submitted_date')} | {r.get('decision_date')} | {r.get('status')} | "
                  f"{r.get('application_type')!r} | {r.get('address')!r} | {r.get('lat')},{r.get('lng')} | {str(r.get('description'))[:60]!r}")
        return True
    headers = {**_h(), "Prefer": "resolution=merge-duplicates,return=minimal"}
    try:
        async with httpx.AsyncClient(timeout=60) as c:
            r = await c.post(
                f"{SUPABASE_URL}/rest/v1/planning_applications?on_conflict=council_id,reference",
                json=records, headers=headers,
            )
            if r.status_code not in (200, 201, 204):
                cid_hint = records[0].get("council_id") if records else "?"
                print(f"    ✗ Upsert HTTP {r.status_code} (council_id={cid_hint}): {r.text[:300]}")
                return False
            return True
    except Exception as e:
        cid_hint = records[0].get("council_id") if records else "?"
        print(f"    ✗ Upsert exception (council_id={cid_hint}): {e}")
        return False


async def _supa_patch_council(council_id: int, data: dict):
    if DRY_RUN:
        return
    async with httpx.AsyncClient(timeout=10) as c:
        await c.patch(
            f"{SUPABASE_URL}/rest/v1/councils",
            params={"id": f"eq.{council_id}"},
            json=data,
            headers={**_h(), "Prefer": "return=minimal"},
        )


async def _supa_increment_empty_runs(council_id: int):
    if DRY_RUN:
        return
    async with httpx.AsyncClient(timeout=10) as c:
        try:
            await c.post(
                f"{SUPABASE_URL}/rest/v1/rpc/increment_empty_runs",
                json={"council_id_param": council_id},
                headers={**_h(), "Prefer": "return=minimal"},
            )
        except Exception as e:
            print(f"    ⚠ Failed to increment empty-run counter (council_id={council_id}): {e}")


# ---------------------------------------------------------------------------
# Geocoding — identical to every other scraper in this project
# ---------------------------------------------------------------------------
async def geocode(postcodes: list[str]) -> dict:
    results = {}
    unique = list({p.strip().upper().replace(" ", "") for p in postcodes if p})
    if not unique:
        return results
    async with httpx.AsyncClient(timeout=15) as c:
        for i in range(0, len(unique), 100):
            try:
                r = await c.post(
                    "https://api.postcodes.io/postcodes",
                    json={"postcodes": unique[i:i + 100]},
                )
                for item in r.json().get("result", []):
                    if item and item.get("result"):
                        results[item["query"]] = (
                            item["result"]["latitude"],
                            item["result"]["longitude"],
                        )
            except Exception as e:
                print(f"    ⚠ Geocoding batch failed ({len(unique[i:i + 100])} postcodes): {e}")
    return results


# ---------------------------------------------------------------------------
# GetApplicationsPortal — one per council
# ---------------------------------------------------------------------------
class GetApplicationsPortal:
    def __init__(self, council_name: str, base_url: str, db_council_id: int):
        self.council_name = council_name
        self.base_url = base_url.rstrip("/")
        self.db_council_id = db_council_id

    def _log(self, msg: str) -> None:
        print(f"    [{self.council_name}] {msg}")

    async def scrape_weekly_lists(self, browser: Browser, weeks_back: int) -> list[dict]:
        all_apps: list[dict] = []
        seen_ids: set[str] = set()
        self.vendor_error = False

        search_page_url = f"{self.base_url}/planning/index.html?fa=getApplications"
        tries = min(4, len(GA_PROXIES)) if GA_PROXIES else 1
        context = page = None
        for shift in range(tries):
            self.proxy_shift = shift
            context = await browser.new_context(**_ctx_options(self.db_council_id, shift))
            page = await context.new_page()
            try:
                await page.goto(search_page_url, wait_until="domcontentloaded", timeout=45_000)
                try:
                    await page.wait_for_load_state("networkidle", timeout=15_000)
                except PlaywrightTimeout:
                    pass
            except Exception as e:
                self._log(f"⚠ Could not load search page (WAF challenge may not be "
                          f"solved, subsequent requests likely to fail): {e}")
            if not GA_PROXIES:
                break
            # a proxy address the portal refuses answers 403/405 even after the page loads: try the next proxy
            probe = None
            for _ in range(2):
                try:
                    probe = await page.evaluate(
                        """async (url) => {
                            const r = await fetch(url, {method: "POST",
                                headers: {"Content-Type": "application/x-www-form-urlencoded"},
                                body: "fa=getReceivedWeeklyList&week=" + new Date().toISOString().slice(0, 0),
                                credentials: "same-origin"});
                            return {status: r.status};
                        }""",
                        f"{self.base_url}/planning/index.html",
                    )
                    break
                except Exception:
                    await asyncio.sleep(4)
            if probe and probe.get("status") not in (403, 405):
                break
            idx = _proxy_index(self.db_council_id, shift)
            GA_BAD.add(idx)
            self._log(f"⚠ proxy {idx} refused (HTTP {probe.get('status') if probe else 'no reply'})"
                      + ("; trying the next proxy" if shift < tries - 1 else "; no more proxies to try"))
            if shift < tries - 1:
                await context.close()

        for i, monday in enumerate(_mondays_back(weeks_back)):
            if should_stop():
                self._log(f"⚠ Time budget reached, stopping at week {monday}")
                break

            if i > 0:
                await asyncio.sleep(4)

            week_str = monday.strftime("%d-%m-%Y")
            result = None
            last_err = None
            for attempt in range(3):
                try:
                    result = await page.evaluate(
                        """async ({url, week}) => {
                            const r = await fetch(url, {
                                method: "POST",
                                headers: {"Content-Type": "application/x-www-form-urlencoded"},
                                body: `fa=getReceivedWeeklyList&week=${week}`,
                                credentials: "same-origin"
                            });
                            const text = await r.text();
                            return {status: r.status, text: text};
                        }""",
                        {"url": f"{self.base_url}/planning/index.html", "week": week_str},
                    )
                    break
                except Exception as e:
                    last_err = e
                    # "Execution context was destroyed": the page was still navigating
                    # (WAF challenge reload) when the fetch ran, which used to lose the
                    # first (current) week on every council. Wait for it to settle, retry.
                    if attempt < 2 and re.search(r"context was destroyed|navigat", str(e), re.I):
                        try:
                            await page.wait_for_load_state("domcontentloaded", timeout=20_000)
                        except Exception:
                            pass
                        await asyncio.sleep(4)
                        continue
                    break
            if result is None:
                self._log(f"⚠ In-page fetch error for week {week_str}: {last_err}")
                continue

            status = result.get("status")
            html = result.get("text", "")
            if status is not None and status >= 400:
                self._log(f"⚠ HTTP {status} for week {week_str}: {html[:200]}")
                continue

            if _is_vendor_error(html):
                self.vendor_error = True
                self._log(f"ℹ Portal is serving the vendor's template-error page "
                          f"(platform-side outage) — not reading further weeks")
                break

            week_apps = _parse_weekly_list(html, self.base_url, self.council_name, week_str)
            via = "POST"
            if not week_apps:
                # 2026-10-11: since ~10-02 the POST returns a page with no results
                # for all 13 councils while a browser GET shows them. Try the way
                # a person does it, quietly, before giving up on the week.
                for via, getter in (("GET", self._fetch_get), ("FORM", self._fetch_form)):
                    try:
                        alt_html = await getter(page, week_str)
                    except Exception as e:
                        self._log(f"  {via} fallback error for {week_str}: {str(e)[:120]}")
                        continue
                    week_apps = _parse_weekly_list(alt_html, self.base_url,
                                                   self.council_name, week_str)
                    if week_apps:
                        self._log(f"  fallback {via} worked for {week_str} "
                                  f"(POST returned no results)")
                        break
                else:
                    via = "none"
            for a in week_apps:
                a["week_monday"] = monday.isoformat()
            new_apps = [a for a in week_apps if a["id"] not in seen_ids]
            for a in new_apps:
                seen_ids.add(a["id"])
            self._log(f"Week {week_str}: {len(week_apps)} results "
                      f"({len(new_apps)} new)")
            all_apps.extend(new_apps)

        await context.close()
        return all_apps

    async def _fetch_get(self, page, week_str: str) -> str:
        """Same request a browser makes when the page is opened with a week."""
        result = await page.evaluate(
            """async (url) => {
                const r = await fetch(url, {credentials: "same-origin"});
                return await r.text();
            }""",
            f"{self.base_url}/planning/index.html?fa=getReceivedWeeklyList&week={week_str}",
        )
        return result or ""

    async def _fetch_form(self, page, week_str: str) -> str:
        """Open the list page, type the week into the form and press Search."""
        await page.goto(f"{self.base_url}/planning/index.html?fa=getReceivedWeeklyList",
                        wait_until="domcontentloaded", timeout=45_000)
        box = page.locator('input[name="week"], input#week').first
        if await box.count() == 0:
            box = page.locator('input[type="text"]').first
        await box.fill(week_str)
        await page.get_by_role("button", name=re.compile("search", re.I)).first.click()
        try:
            await page.wait_for_load_state("networkidle", timeout=20_000)
        except PlaywrightTimeout:
            pass
        return await page.content()

    async def _recheck_pending_post(self, browser: Browser, pending: list[dict]) -> list[dict]:
        updates, labels = [], {}
        tried = ok = blocked = 0
        context = await browser.new_context(**_ctx_options(self.db_council_id, getattr(self, "proxy_shift", 0)))
        page = await context.new_page()
        try:
            await page.goto(f"{self.base_url}/planning/index.html?fa=getApplications", wait_until="domcontentloaded", timeout=45_000)
            try:
                await page.wait_for_load_state("networkidle", timeout=15_000)
            except PlaywrightTimeout:
                pass
            await page.wait_for_timeout(3000)
        except Exception as e:
            self._log(f"⚠ Recheck: could not open the search page: {e}")
            await context.close()
            return []
        for p in pending:
            if should_stop():
                self._log("⚠ Time budget reached mid-recheck, stopping")
                break
            app_id = _extract_id_from_url(p.get("council_url", "") or "")
            if not app_id:
                continue
            try:
                res = await page.evaluate(_FETCH_POST_JS, {"u": f"{self.base_url}/planning/index.html",
                                                          "body": f"fa=getApplication&id={app_id}"})
            except Exception as e:
                self._log(f"⚠ Recheck request failed: {type(e).__name__}")
                continue
            tried += 1
            if res["status"] != 200 or "Human Verification" in res["text"][:4000]:
                blocked += 1
                self._log(f"⚠ Recheck blocked (HTTP {res['status']}) after {ok} pages; {blocked} of 3 allowed")
                if blocked >= 3:
                    self._log("⚠ Recheck stopped: the site is asking for human verification; the next run continues")
                    break
                await asyncio.sleep(60)
                continue
            ok += 1
            out = _welsh_outcome(_parse_detail_page(res["text"]))
            if out:
                status, dd, label = out
                labels[label] = labels.get(label, 0) + 1
                updates.append({"reference": p["reference"], "status": status, "decision_date": dd})
            await asyncio.sleep(RECHECK_DELAY)
        await context.close()
        top = sorted(labels.items(), key=lambda kv: -kv[1])[:10]
        self._log(f"Recheck: read {ok} of {len(pending)} pending pages ({tried} requests); {len(updates)} now decided; labels {top}")
        return updates

    async def recheck_pending(self, browser: Browser,
                               pending: list[dict]) -> list[dict]:
        if not pending:
            return []
        if self.council_name in POST_DETAIL_COUNCILS:
            return await self._recheck_pending_post(browser, pending)
        updates = []
        context = await browser.new_context(**_ctx_options(self.db_council_id, getattr(self, "proxy_shift", 0)))
        page = await context.new_page()
        for p in pending:
            if should_stop():
                self._log(f"⚠ Time budget reached mid-recheck, stopping")
                break
            app_id = _extract_id_from_url(p.get("council_url", "") or "")
            if not app_id:
                continue
            url = f"{self.base_url}/planning/index.html?fa=getApplication&id={app_id}"
            try:
                response = await page.goto(url, wait_until="domcontentloaded", timeout=30_000)
                try:
                    await page.wait_for_load_state("networkidle", timeout=10_000)
                except PlaywrightTimeout:
                    pass
            except Exception:
                continue
            if response is not None and response.status >= 400:
                continue
            html = await page.content()
            fields = _parse_detail_page(html)
            decision = fields.get("Decision", "").strip()
            if decision:
                updates.append({
                    "reference": p["reference"],
                    "status": _normalise_status(decision),
                    "decision_date": _parse_uk_date(fields.get("Decision Issued Date", "")),
                })
        await context.close()
        if updates:
            self._log(f"Recheck: {len(updates)} of {len(pending)} previously-pending "
                      f"application(s) now have a real decision")
        return updates


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------
async def process_council(portal: GetApplicationsPortal, browser: Browser,
                           sem: asyncio.Semaphore, weeks_back: int,
                           pending_recheck: Optional[list[dict]] = None) -> int:
    global _vendor_error_streak, _platform_down
    async with sem:
        if _platform_down:
            print(f"\n[{portal.council_name}] — skipped: platform-wide vendor error "
                  f"seen on {VENDOR_ERROR_STOP_AFTER} councils in a row")
            return "PLATFORM_DOWN_SKIP"

        await asyncio.sleep(COUNCIL_DELAY_SECONDS)

        cid = portal.db_council_id
        print(f"\n[{portal.council_name}] (council_id={cid})")

        if should_stop():
            print(f"    [{portal.council_name}] — skipping, time budget reached "
                  f"({elapsed_minutes():.1f} min elapsed)")
            return "TIME_BUDGET_SKIP"

        try:
            raw_apps = await portal.scrape_weekly_lists(browser, weeks_back)
        except Exception as e:
            print(f"    [{portal.council_name}] ✗ Error: {e}")
            return 0

        if getattr(portal, "vendor_error", False):
            _vendor_error_streak += 1
            if _vendor_error_streak >= VENDOR_ERROR_STOP_AFTER and not _platform_down:
                _platform_down = True
                print(f"    ℹ PLATFORM DOWN: {_vendor_error_streak} councils in a row returned the "
                      f"vendor's error page — skipping the rest of this run")
            return "VENDOR_ERROR"
        _vendor_error_streak = 0

        recheck_updates = []
        if pending_recheck:
            try:
                recheck_updates = await portal.recheck_pending(browser, pending_recheck)
            except Exception as e:
                print(f"    [{portal.council_name}] ⚠ Recheck error: {e}")

        if not raw_apps and not recheck_updates:
            await _supa_patch_council(cid, {
                "last_scraped_at": datetime.now(timezone.utc).isoformat()
            })
            await _supa_increment_empty_runs(cid)
            return 0

        apps = []
        for a in raw_apps:
            address = a.get("address", "")
            apps.append({
                "reference":        a.get("reference"),
                "address":          address,
                "postcode":         _extract_postcode(address),
                "description":      a.get("description"),
                "application_type": None,
                "status":           "pending",
                "submitted_date":   a.get("week_monday"),
                "decision_date":    None,
                "council_url":      a.get("council_url"),
            })

        seen: set[str] = set()
        unique_apps = []
        for a in apps:
            if a["reference"] and a["reference"] not in seen:
                seen.add(a["reference"])
                unique_apps.append(a)
        apps = unique_apps

        need = [a["postcode"] for a in apps if a.get("postcode")]
        if need:
            print(f"    [{portal.council_name}] Geocoding {len(set(need))} postcodes…")
            coords = await geocode(need)
            for app in apps:
                if app.get("postcode"):
                    pc = app["postcode"].strip().upper().replace(" ", "")
                    if pc in coords:
                        app["lat"], app["lng"] = coords[pc]

        geocoded = [(a.get("lat"), a.get("lng")) for a in apps if a.get("lat") and a.get("lng")]
        if geocoded:
            import statistics
            centroid_lat = statistics.median(g[0] for g in geocoded)
            centroid_lng = statistics.median(g[1] for g in geocoded)
            fallback_count = 0
            for app in apps:
                if not app.get("lat"):
                    app["lat"] = centroid_lat
                    app["lng"] = centroid_lng
                    app["geocode_quality"] = "centroid"
                    fallback_count += 1
            if fallback_count:
                print(f"    [{portal.council_name}] Council centroid fallback for {fallback_count} apps")

        records = [{
            "council_id":       cid,
            "reference":        a["reference"],
            "address":          a.get("address"),
            "postcode":         a.get("postcode"),
            "lat":              a.get("lat"),
            "lng":              a.get("lng"),
            "description":      a.get("description"),
            "application_type": a.get("application_type"),
            "status":           a.get("status", "pending"),
            "submitted_date":   a.get("submitted_date"),
            "decision_date":    a.get("decision_date"),
            "council_url":      a.get("council_url"),
            "source":           "getapplications_scraper",
        } for a in apps]

        for u in recheck_updates:
            records.append({
                "council_id": cid,
                "reference":  u["reference"],
                "status":     u["status"],
                "decision_date": u["decision_date"],
                "source":     "getapplications_scraper",
            })

        if records:
            print(f"    [{portal.council_name}] Upserting {len(records)} records with council_id={cid}")

        BATCH = 20
        saved = 0
        ok = True
        for i in range(0, len(records), BATCH):
            if await _supa_upsert(records[i:i + BATCH]):
                saved += len(records[i:i + BATCH])
            else:
                ok = False

        if ok:
            await _supa_patch_council(cid, {
                "coverage_source": "getapplications_scraper",
                "last_scraped_at": datetime.now(timezone.utc).isoformat(),
                "last_saved_at": datetime.now(timezone.utc).isoformat(),
                "consecutive_empty_runs": 0,
                "active": True,
            })
            print(f"    [{portal.council_name}] ✓ Saved {saved}")
        else:
            print(f"    [{portal.council_name}] ⚠ Partial save: {saved} of {len(records)}")
            if saved > 0:
                await _supa_patch_council(cid, {
                    "last_saved_at": datetime.now(timezone.utc).isoformat(),
                    "consecutive_empty_runs": 0,
                })
        return saved


async def main():
    print(f"[{datetime.now(timezone.utc).isoformat()}] PlanFind getApplications-family scraper (Playwright)")
    print(f"Weeks back:  {WEEKS_BACK}")
    print(f"Concurrency: {CONCURRENCY}")
    print(f"Budget:      {MAX_MINUTES} minutes")
    print(f"SUPABASE:    {'set' if SUPABASE_URL else 'NOT SET'}\n")

    if not SUPABASE_URL or not SUPABASE_KEY:
        print("ERROR: Set SUPABASE_URL and SUPABASE_KEY")
        sys.exit(1)

    try:
        from getapplications_councils import GETAPPLICATIONS_COUNCILS, COUNCIL_DB_IDS
    except ImportError:
        print("ERROR: getapplications_councils.py not found")
        sys.exit(1)

    unresolved = [name for name, cid in COUNCIL_DB_IDS.items() if cid is None]
    if unresolved:
        print("ERROR: the following councils still have a placeholder "
              "(None) DB id in getapplications_councils.py:")
        for name in unresolved:
            print(f"  - {name}")
        print("\nRun getapplications_councils.py's INSERT_SQL in Supabase first, "
              "then replace each None above with the real id Supabase assigns.")
        sys.exit(1)

    to_scrape = [
        GetApplicationsPortal(name, base_url, COUNCIL_DB_IDS[name])
        for name, base_url in GETAPPLICATIONS_COUNCILS
        if not ONLY or any(o in name.lower() for o in ONLY)
    ]
    if ONLY:
        print(f"ONLY: {[p.council_name for p in to_scrape]}   DRY_RUN: {DRY_RUN}")
        if not to_scrape:
            print("ERROR: ONLY matched no council in getapplications_councils.py")
            sys.exit(1)
    council_ids = [p.db_council_id for p in to_scrape]

    pending_by_council: dict[int, list[dict]] = {cid: [] for cid in council_ids}
    try:
        ids_csv = ",".join(str(i) for i in council_ids)
        if RECHECK_ORDER == "random":
            # oldest-first keeps re-reading applications that really are still undecided; a random sample reaches them all in turn
            import random
            all_pending = await _supa_get(
                "planning_applications",
                select="council_id,reference,council_url",
                status="eq.pending",
                council_id=f"in.({ids_csv})",
                limit="3000",
            )
            pending_rows = random.sample(all_pending, min(RECHECK_LIMIT, len(all_pending)))
            print(f"Pending recheck order: random sample of {len(pending_rows)} from {len(all_pending)} pending")
        else:
            pending_rows = await _supa_get(
                "planning_applications",
                select="council_id,reference,council_url",
                status="eq.pending",
                council_id=f"in.({ids_csv})",
                order="submitted_date.asc",
                limit=str(RECHECK_LIMIT),
            )
        for row in pending_rows:
            pending_by_council.setdefault(row["council_id"], []).append(row)
        print(f"Pending recheck: {len(pending_rows)} applications across "
              f"{len(to_scrape)} councils (bounded to {RECHECK_LIMIT} total)\n")
    except Exception as e:
        print(f"⚠ Failed to fetch pending recheck list (continuing without it): {e}\n")

    print(f"Scraping {len(to_scrape)} councils via a real browser "
          f"(REQUIRED — see module docstring: an AWS WAF JS challenge "
          f"cannot be passed by a plain HTTP client) — MUST run on the "
          f"UK runner too, for the separate IP-range block…\n")

    async with async_playwright() as pw:
        _launch_kw = {"proxy": {"server": "per-context"}} if GA_PROXIES else {}
        if GA_PROXIES:
            print(f"Using {len(GA_PROXIES)} proxies (GA_PROXY_URLS); each council sticks to one.")
        browser = await pw.chromium.launch(headless=True, args=BROWSER_ARGS, **_launch_kw)
        print(f"Chromium launched: {browser.version}\n")

        sem = asyncio.Semaphore(CONCURRENCY)
        results = await asyncio.gather(
            *[process_council(p, browser, sem, WEEKS_BACK,
                               pending_recheck=pending_by_council.get(p.db_council_id))
              for p in to_scrape],
            return_exceptions=True,
        )

        await browser.close()

    total = sum(r for r in results if isinstance(r, int))
    time_skipped = sum(1 for r in results if r == "TIME_BUDGET_SKIP")
    vendor_errors = sum(1 for r in results if r == "VENDOR_ERROR")
    platform_skipped = sum(1 for r in results if r == "PLATFORM_DOWN_SKIP")
    zero_result = sum(1 for r in results if r == 0)
    errors = sum(1 for r in results if isinstance(r, Exception))

    print("\n" + "=" * 50)
    print(f"Finished in {elapsed_minutes():.1f} minutes")
    print(f"Applications saved: {total}")
    if zero_result:
        print(f"Saved 0 (other reason — see per-council log lines above): {zero_result} councils")
    if time_skipped:
        print(f"Skipped (time budget): {time_skipped} councils")
    if vendor_errors or platform_skipped:
        print(f"ℹ PLATFORM OUTAGE (vendor template error, not our scraper): "
              f"{vendor_errors} councils showed the error page, "
              f"{platform_skipped} skipped. Nothing was changed in the database. "
              f"Re-run once the portals load normally.")
    if errors:
        print(f"Errors: {errors}")
        for r in results:
            if isinstance(r, Exception):
                print(f"  {r!r}")


if __name__ == "__main__":
    asyncio.run(main())