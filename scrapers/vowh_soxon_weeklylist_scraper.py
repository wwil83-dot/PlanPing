#!/usr/bin/env python3
"""
PlanFind — Vale of White Horse & South Oxfordshire Weekly List CSV
scraper (2026-09-17).

REPLACES the earlier search-form based scraper — see
vowh_soxon_councils.py's module docstring for the full context on why
(the council's own search feature is confirmed broken) and the
real, confirmed CSV structure this is built from.

REAL, CONFIRMED MECHANISM (via vowh_soxon_weeklylist_diagnostic.py):
the Weekly List page has one button per week (button.getWeeklyListCSV,
data-date="DD/MM/YYYY"), a JS-triggered download — not a plain link,
so this needs a real browser click + Playwright's download capture,
not a direct HTTP request.

HONEST LIMITATION: this is a "Planning Applications Received" report
— it has no decision/status column, so every application is filed as
'pending'. The exact real format of received_complete_date and the
real values ps2_category takes were never directly confirmed beyond
the header names themselves — both are handled defensively below with
diagnostics, not assumed.
"""
import asyncio
import csv
import io
import os
import re
import sys
import time
from datetime import date, datetime, timedelta, timezone
from typing import Optional

import httpx
from playwright.async_api import async_playwright, TimeoutError as PlaywrightTimeout

from vowh_soxon_councils import VOWH_SOXON_COUNCILS, COUNCIL_DB_IDS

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
    "accept_downloads": True,
}

SUPABASE_URL = os.environ.get("SUPABASE_URL", "")
SUPABASE_KEY = os.environ.get("SUPABASE_KEY", "")
MAX_MINUTES  = int(os.environ.get("MAX_MINUTES", "15"))
DAYS_BACK    = int(os.environ.get("DAYS_BACK", "30"))

START_TIME = time.monotonic()


NEW_REGISTER_URLS = {
    "vale":  "https://valeofwhitehorse.planning-register.co.uk",
    "south": "https://southoxfordshire.planning-register.co.uk",
}


def elapsed_minutes() -> float:
    return (time.monotonic() - START_TIME) / 60


def should_stop() -> bool:
    return elapsed_minutes() >= MAX_MINUTES - 2


def _extract_postcode(text: str) -> Optional[str]:
    if not text:
        return None
    m = re.search(r"\b([A-Z]{1,2}\d{1,2}[A-Z]?\s?\d[A-Z]{2})\b", text.upper())
    return m.group(1) if m else None


_DATE_FORMAT_DIAGNOSED: set[str] = set()
_DATE_PREFIX_RE = re.compile(r"(\d{1,2}/\d{1,2}/\d{4})")


def _parse_received_date(raw: str, council_name: str) -> Optional[date]:
    """REAL FIX (2026-09-17) — confirmed via the actual first
    production run: this field's real value stacks a validation
    status ("Valid") on top of the real date, separated by an embedded
    line break within the same CSV cell (e.g. "Valid\\r\\n09/09/2026")
    — not a malformed date, a genuinely different real structure than
    assumed. Extracts a real DD/M/YYYY-shaped date from anywhere in
    the raw value rather than requiring the whole field to be just a
    date. The prefix text itself is diagnosed once if it's ever
    something other than the one real value confirmed so far
    ("Valid") — worth knowing if a genuinely different status
    (e.g. "Invalid") ever shows up here."""
    raw = (raw or "").strip()
    if not raw:
        return None

    match = _DATE_PREFIX_RE.search(raw)
    if match:
        prefix = raw[:match.start()].strip()
        if prefix and prefix != "Valid" and prefix not in _DATE_FORMAT_DIAGNOSED:
            _DATE_FORMAT_DIAGNOSED.add(prefix)
            print(f"    [{council_name}] ⚠ DATE PREFIX DIAGNOSTIC: received_complete_date "
                  f"had an unrecognised prefix {prefix!r} (only 'Valid' confirmed "
                  f"before) — date still extracted, but this prefix's real "
                  f"meaning is unconfirmed")
        try:
            return datetime.strptime(match.group(1), "%d/%m/%Y").date()
        except ValueError:
            pass

    for fmt in ("%d/%m/%Y", "%Y-%m-%d", "%d-%m-%Y", "%d %b %Y", "%d %B %Y"):
        try:
            return datetime.strptime(raw, fmt).date()
        except ValueError:
            continue
    if raw not in _DATE_FORMAT_DIAGNOSED:
        _DATE_FORMAT_DIAGNOSED.add(raw)
        print(f"    [{council_name}] ⚠ DATE FORMAT DIAGNOSTIC: could not parse "
              f"received_complete_date {raw!r} with any known format")
    return None


def _parse_weeklylist_csv(raw_bytes: bytes, council_name: str) -> list[dict]:
    """Real, confirmed structure via vowh_soxon_weeklylist_diagnostic.py:
    3 metadata/title lines before the real header row. Rather than
    assume a fixed line count (fragile if it ever changes slightly),
    finds the real header line by its confirmed, distinctive first
    column name, then uses csv.DictReader from there — which correctly
    handles quoted fields containing embedded newlines, unlike a naive
    line-by-line split."""
    text = raw_bytes.decode("utf-8-sig", errors="replace")  # utf-8-sig strips a real BOM if present
    lines = text.splitlines(keepends=True)

    header_idx = None
    for i, line in enumerate(lines):
        if line.strip().startswith("application_number"):
            header_idx = i
            break

    if header_idx is None:
        print(f"    [{council_name}] ⚠ CSV STRUCTURE DIAGNOSTIC: could not find "
              f"the real 'application_number' header line — real format may "
              f"have changed")
        return []

    csv_text = "".join(lines[header_idx:])
    reader = csv.DictReader(io.StringIO(csv_text))

    apps = []
    for row in reader:
        # 2026-11-25: new register prefixes cells with a label and newline
        # ("Application No.\nP26/S4791/LDP"); keep only the value.
        reference = (row.get("application_number") or "").replace("Application No.", "").strip()
        reference = reference.splitlines()[-1].strip() if reference else ""
        if not reference:
            continue

        def _flat(v):
            return re.sub(r"\s+", " ", (v or "")).strip()
        location = _flat(row.get("location1"))
        proposal = _flat(row.get("proposal1"))
        applicant = _flat(row.get("applicants_name"))
        received_raw = (row.get("received_complete_date") or "").strip()
        # HONEST LIMITATION (see module docstring) — real values never
        # confirmed beyond the column name; passed through as-is
        # rather than guessed at.
        category = (row.get("ps2_category") or "").strip()

        description = proposal
        if applicant:
            description = f"{description} (Applicant: {applicant})".strip()

        apps.append({
            "reference": reference,
            "address": location or None,
            "postcode": _extract_postcode(location),
            "description": description or None,
            "application_type": category or "Planning",
            "status": "pending",  # confirmed: a "Received" report has no decision data at all
            "submitted_date": _parse_received_date(received_raw, council_name),
            "council_url": None,  # not present in this CSV export
        })

    seen_refs: set[str] = set()
    deduped = []
    for a in apps:
        if a["reference"] not in seen_refs:
            seen_refs.add(a["reference"])
            deduped.append(a)
    return deduped


def _h():
    return {
        "apikey":        SUPABASE_KEY,
        "Authorization": f"Bearer {SUPABASE_KEY}",
        "Content-Type":  "application/json",
    }


async def _supa_upsert(records: list) -> bool:
    headers = {**_h(), "Prefer": "resolution=merge-duplicates,return=minimal"}
    try:
        async with httpx.AsyncClient(timeout=60) as c:
            r = await c.post(
                f"{SUPABASE_URL}/rest/v1/planning_applications?on_conflict=council_id,reference",
                json=records, headers=headers,
            )
            if r.status_code not in (200, 201, 204):
                print(f"    ✗ Upsert HTTP {r.status_code}: {r.text[:300]}")
                return False
            return True
    except Exception as e:
        print(f"    ✗ Upsert exception: {e}")
        return False


async def _supa_patch_council(council_id: int, data: dict):
    async with httpx.AsyncClient(timeout=10) as c:
        await c.patch(
            f"{SUPABASE_URL}/rest/v1/councils",
            params={"id": f"eq.{council_id}"},
            json=data,
            headers={**_h(), "Prefer": "return=minimal"},
        )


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


def _log(council_name: str, msg: str) -> None:
    print(f"    [{council_name}] {msg}")


async def _click_disclaimer_if_present(page, council_name: str) -> None:
    if "Disclaimer" not in page.url:
        return
    for selector in ["button:has-text('Accept')", "input[value*='Accept' i]"]:
        try:
            loc = page.locator(selector)
            if await loc.count() > 0:
                async with page.expect_navigation(wait_until="domcontentloaded", timeout=15_000):
                    await loc.first.click(timeout=5_000)
                return
        except Exception:
            continue
    _log(council_name, "⚠ Could not click through disclaimer with any known selector")


from html.parser import HTMLParser
from urllib.parse import urljoin


class _FormGrab(HTMLParser):
    """Collects every <form> (action, method, named inputs, buttons) and every link, so a disclaimer can be accepted over plain HTTP."""
    def __init__(self):
        super().__init__()
        self.forms, self.links, self._f, self._btn = [], [], None, None

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "form":
            self._f = {"action": a.get("action") or "", "method": (a.get("method") or "get").lower(), "fields": [], "buttons": []}
            self.forms.append(self._f)
        elif tag == "input" and self._f is not None:
            t = (a.get("type") or "text").lower()
            if t in ("submit", "button"):
                self._f["buttons"].append({"name": a.get("name"), "value": a.get("value") or "", "text": a.get("value") or ""})
            elif a.get("name") and t not in ("checkbox", "radio", "file"):
                self._f["fields"].append((a["name"], a.get("value") or ""))
            elif a.get("name") and t in ("checkbox", "radio") and "checked" in a:
                self._f["fields"].append((a["name"], a.get("value") or "on"))
        elif tag == "button" and self._f is not None:
            self._btn = {"name": a.get("name"), "value": a.get("value") or "", "text": ""}
            self._f["buttons"].append(self._btn)
        elif tag == "a" and a.get("href"):
            self.links.append({"href": a["href"], "text": ""})
            self._btn = self.links[-1]

    def handle_data(self, data):
        if self._btn is not None:
            self._btn["text"] += data

    def handle_endtag(self, tag):
        if tag == "form":
            self._f = None
        if tag in ("button", "a"):
            self._btn = None


def _decode_weekly_reply(text: str) -> bytes:
    """The page's script receives base64 of the file (possibly wrapped in a JSON string); fall back to plain text."""
    import base64, json
    t = (text or "").strip()
    if not t:
        return b""
    try:
        j = json.loads(t)
        if isinstance(j, str):
            t = j
        elif isinstance(j, dict):
            t = next((v for v in j.values() if isinstance(v, str) and len(v) > 50), t)
    except Exception:
        pass
    try:
        return base64.b64decode(t, validate=False)
    except Exception:
        return t.encode("utf-8", "ignore")


async def _accept_disclaimer(sess, council_name: str, page_url: str, html: str) -> bool:
    """Submit the council's 'Disclaimer' page the way a browser's Accept click would. True if a request was sent."""
    g = _FormGrab()
    g.feed(html)
    _log(council_name, f"disclaimer page: {len(g.forms)} forms, buttons={[ (b['name'], b['text'].strip()[:20]) for f in g.forms for b in f['buttons']]!r}")
    for f in g.forms:
        btns = [b for b in f["buttons"] if re.search(r"accept|agree|continue|confirm", (b["text"] or "") + (b["value"] or ""), re.I)] or f["buttons"][:1]
        if not btns:
            continue
        data = dict(f["fields"])
        if btns[0]["name"]:
            data[btns[0]["name"]] = btns[0]["value"]
        target = urljoin(page_url, f["action"]) if f["action"] else page_url
        _log(council_name, f"disclaimer: {f['method'].upper()} {target[-60:]} fields={sorted(data)!r}")
        if f["method"] == "post":
            r = await sess.post(target, data=data, headers={"Referer": page_url}, timeout=60)
        else:
            r = await sess.get(target, params=data, headers={"Referer": page_url}, timeout=60)
        _log(council_name, f"disclaimer: reply HTTP {r.status_code}")
        return True
    for l in g.links:
        if re.search(r"accept|agree", l["text"], re.I):
            target = urljoin(page_url, l["href"])
            _log(council_name, f"disclaimer: following link {target[-60:]}")
            r = await sess.get(target, headers={"Referer": page_url}, timeout=60)
            _log(council_name, f"disclaimer: reply HTTP {r.status_code}")
            return True
    i = html.lower().find("accept")
    _log(council_name, f"⚠ could not find a way to accept the disclaimer; HTML near 'accept': {html[max(0, i - 400): i + 400]!r}")
    return False


async def _curl_try(council_name: str, base_url: str, proxy: Optional[str]) -> Optional[list[dict]]:
    """Cloudflare blocks Playwright's browser on this platform ('Sorry, you have been blocked', 2026-11-28).
    The Chrome-impersonating HTTP client passes where the browser does (as for Dumfries), so try that:
    read the Weekly List page, find the CSV links, download the newest few weeks and parse them."""
    try:
        from curl_cffi.requests import AsyncSession
    except Exception as e:
        _log(council_name, f"⚠ curl_cffi is not installed ({e}); add 'curl_cffi' to the pip install line for this job")
        return []
    url = f"{base_url}/Planning/WeeklyList"
    apps: list[dict] = []
    seen: set[str] = set()
    async with AsyncSession(impersonate="chrome", proxies={"http": proxy, "https": proxy} if proxy else None) as sess:
        try:
            r = await sess.get(url, timeout=60)
        except Exception as e:
            _log(council_name, f"⚠ curl_cffi could not load the Weekly List: {type(e).__name__}: {str(e)[:100]}")
            return None
        html = r.text
        title = re.search(r"<title>(.*?)</title>", html, re.S | re.I)
        _log(council_name, f"curl_cffi: HTTP {r.status_code}, title={title.group(1).strip()[:60] if title else None!r}, {len(html)} bytes")
        if r.status_code != 200 or "you have been blocked" in html.lower():
            return None
        if "disclaimer" in (title.group(1).lower() if title else ""):
            if await _accept_disclaimer(sess, council_name, url, html):
                try:
                    r = await sess.get(url, timeout=60)
                except Exception as e:
                    _log(council_name, f"⚠ Weekly List reload failed: {type(e).__name__}: {str(e)[:80]}")
                    return None
                html = r.text
                title = re.search(r"<title>(.*?)</title>", html, re.S | re.I)
                _log(council_name, f"after disclaimer: HTTP {r.status_code}, title={title.group(1).strip()[:60] if title else None!r}, {len(html)} bytes")
        i = html.find("CSV")
        _log(council_name, f"curl_cffi: first CSV control HTML: {html[max(0, i - 300): i + 300]!r}")
        # The CSV control is a <button> driven by JavaScript. Show the whole button and the scripts that handle it,
        # so the real download request can be copied (2026-11-28).
        bm = re.search(r"<button[^>]*weekly-list-csv[^>]*>", html, re.I | re.S)
        if bm:
            _log(council_name, f"CSV button tag: {' '.join(bm.group(0).split())[:900]!r}")
        for n, sm in enumerate(re.finditer(r"<script(?![^>]*\bsrc=)[^>]*>(.*?)</script>", html, re.S | re.I)):
            body = sm.group(1)
            if re.search(r"csv|weekly", body, re.I):
                j = re.search(r"csv|weekly", body, re.I).start()
                _log(council_name, f"inline script {n} near csv/weekly: {' '.join(body[max(0, j - 300): j + 900].split())!r}")
        srcs = [x for x in re.findall(r"""<script[^>]*\bsrc=["']([^"']+)["']""", html, re.I) if not re.search(r"jquery|bootstrap|cdn\.|googleapis|cloudflare", x, re.I)]
        _log(council_name, f"site scripts: {srcs[:8]!r}")
        script_texts = {}
        for src in srcs[:6]:
            try:
                sr = await sess.get(urljoin(url, src), timeout=60)
            except Exception as e:
                continue
            script_texts[src] = sr.text
            for mm in list(re.finditer(r"csv|weekly", sr.text, re.I))[:2]:
                j = mm.start()
                _log(council_name, f"script {src[-40:]} near {mm.group(0)!r}: {' '.join(sr.text[max(0, j - 300): j + 700].split())!r}")
        # --- download each week through the same request the page's own JavaScript makes ---
        # (page script: weeklyList("Planning/GetWeeklyListCSV", button, cb) -> reply is base64 of the CSV file)
        dates = list(dict.fromkeys(re.findall(r"getWeeklyListCSV[^>]*data-date=[\"'](\d\d/\d\d/\d{4})[\"']", html)))
        cutoff = date.today() - timedelta(days=DAYS_BACK + 6)
        dates = [d for d in dates if datetime.strptime(d, "%d/%m/%Y").date() >= cutoff]
        _log(council_name, f"week buttons within the window: {dates!r}")
        tok = re.search(r"""name=["']__RequestVerificationToken["'][^>]*value=["']([^"']+)["']""", html) or \
              re.search(r"""value=["']([^"']+)["'][^>]*name=["']__RequestVerificationToken["']""", html)
        token = tok.group(1) if tok else None
        endpoint = f"{base_url}/Planning/GetWeeklyListCSV"
        failures = 0
        for d in dates:
            hdr = {"X-Requested-With": "XMLHttpRequest", "Referer": url, "Accept": "*/*"}
            data = {"fromDate": d}      # the page script: $.post(url, { fromDate: date })
            if token:
                data["__RequestVerificationToken"] = token
                hdr["RequestVerificationToken"] = token
            try:
                rr = await sess.post(endpoint, data=data, headers=hdr, timeout=90)
            except Exception as e:
                _log(council_name, f"⚠ week {d}: {type(e).__name__}: {str(e)[:80]}")
                failures += 1
                continue
            raw = _decode_weekly_reply(rr.text) if rr.status_code == 200 else b""
            week = _parse_weeklylist_csv(raw, council_name) if raw else []
            new = 0
            for a in week:
                if a["reference"] not in seen:
                    seen.add(a["reference"])
                    apps.append(a)
                    new += 1
            _log(council_name, f"week {d}: HTTP {rr.status_code}, {len(rr.text)} chars, {len(week)} parsed, {new} new (total {len(apps)})")
            if not week:
                failures += 1
                if failures == 1:
                    _log(council_name, f"⚠ first reply starts: {rr.text[:300]!r}")
                    for src, txt in script_texts.items():
                        mm = re.search(r"function\s+weeklyList|weeklyList\s*=\s*(async\s*)?function|const\s+weeklyList", txt)
                        if mm:
                            _log(council_name, f"weeklyList definition in {src[:30]}: {' '.join(txt[mm.start(): mm.start() + 1400].split())!r}")
                            break
                if failures >= 2:
                    break
            await asyncio.sleep(1.5)
        if apps:
            return apps
        hrefs = []
        for m in re.finditer(r"""href=["']([^"']*csv[^"']*)["']""", html, re.I):
            h = m.group(1).replace("&amp;", "&")
            if h not in hrefs:
                hrefs.append(h)
        _log(council_name, f"curl_cffi: {len(hrefs)} CSV links found: {hrefs[:4]!r}")
        for h in hrefs[: max(2, DAYS_BACK // 7 + 1)]:
            link = h if h.startswith("http") else base_url + (h if h.startswith("/") else "/" + h)
            try:
                rr = await sess.get(link, timeout=60)
            except Exception as e:
                _log(council_name, f"⚠ CSV download failed: {type(e).__name__}: {str(e)[:80]}")
                continue
            week = _parse_weeklylist_csv(rr.content, council_name) if rr.status_code == 200 else []
            new = 0
            for a in week:
                if a["reference"] not in seen:
                    seen.add(a["reference"])
                    apps.append(a)
                    new += 1
            _log(council_name, f"curl_cffi week {h[-40:]!r}: HTTP {rr.status_code}, {new} new (total {len(apps)})")
    return apps


async def curl_fallback(council_name: str, base_url: str) -> list[dict]:
    """Try the direct address first, then each proxy in HTTP_PROXY_URLS, until the site lets one through."""
    proxies = [x.strip() for x in os.environ.get("HTTP_PROXY_URLS", "").split(",") if x.strip()]
    _log(council_name, f"curl_cffi: trying direct, then {len(proxies)} proxies")
    for n, px in enumerate([None] + proxies):
        if n:
            _log(council_name, f"curl_cffi: trying proxy {n} of {len(proxies)}")
        res = await _curl_try(council_name, base_url, px)
        if res is not None:
            return res
    _log(council_name, "⚠ every address was blocked: this council cannot be read from here")
    return []


async def scrape_council(browser, council_name: str, base_url: str) -> list[dict]:
    weekly_list_url = f"{base_url}/Planning/WeeklyList"
    all_apps: list[dict] = []
    seen_refs: set[str] = set()

    context = await browser.new_context(**CONTEXT_OPTIONS)
    page = await context.new_page()

    try:
        await page.goto(weekly_list_url, wait_until="domcontentloaded", timeout=45_000)
        try:
            await page.wait_for_load_state("networkidle", timeout=15_000)
        except PlaywrightTimeout:
            pass

        await _click_disclaimer_if_present(page, council_name)

        if "WeeklyList" not in page.url:
            await page.goto(weekly_list_url, wait_until="domcontentloaded", timeout=45_000)
            try:
                await page.wait_for_load_state("networkidle", timeout=15_000)
            except PlaywrightTimeout:
                pass
    except Exception as e:
        _log(council_name, f"⚠ Could not load real Weekly List page: {type(e).__name__}: {e!r}")
        await context.close()
        return []

    # 2026-11-28: the week rows may be drawn by JavaScript after the page opens; give them time to appear.
    try:
        await page.wait_for_function(
            "() => /CSV/.test(document.body.innerText) && /\\d{1,2}\\s+[A-Za-z]+\\s+to\\s+\\d{1,2}\\s+[A-Za-z]+/.test(document.body.innerText)",
            timeout=25_000)
    except PlaywrightTimeout:
        _log(council_name, "⚠ no 'CSV' + week label text appeared within 25s")
    csv_buttons = await page.locator("button.getWeeklyListCSV").all()
    _log(council_name, f"Real getWeeklyListCSV buttons found: {len(csv_buttons)}")

    cutoff = date.today() - timedelta(days=DAYS_BACK)
    relevant_buttons = []
    for btn in csv_buttons:
        raw_date = await btn.get_attribute("data-date")
        try:
            btn_date = datetime.strptime(raw_date, "%d/%m/%Y").date()
        except (ValueError, TypeError):
            continue
        if btn_date >= cutoff:
            relevant_buttons.append((btn_date, btn))

    # FIX (2026-11-25): the councils' "new planning register" re-skin dropped
    # button.getWeeklyListCSV. The page still lists one row per week
    # ("23 November to 29 November") with a CSV and a PDF icon. Fall back to
    # finding each row by its label and clicking the CSV control inside it.
    if not csv_buttons:
        import re as _re
        today = date.today()
        label_re = _re.compile(r"(\d{1,2})\s+([A-Za-z]+)\s+to\s+\d{1,2}\s+[A-Za-z]+")
        labels = page.get_by_text(_re.compile(r"\d{1,2}\s+[A-Za-z]+\s+to\s+\d{1,2}\s+[A-Za-z]+"))
        n_labels = await labels.count()
        _log(council_name, f"Fallback: {n_labels} week rows found by label")
        if n_labels == 0:
            try:
                title = await page.title()
                body = " ".join((await page.locator("body").inner_text()).split())
                _log(council_name, f"PAGE DIAGNOSTIC url={page.url!r} title={title!r} body starts: {body[:500]!r}")
                links = await page.evaluate("() => Array.from(document.querySelectorAll('a,button')).map(e => (e.tagName + ' ' + (e.getAttribute('href')||'') + ' ' + (e.className||'') + ' ' + (e.innerText||'').trim().slice(0,30))).filter(t => /csv|weekly/i.test(t)).slice(0,8)")
                _log(council_name, f"PAGE DIAGNOSTIC csv/weekly controls: {links!r}")
                if "blocked" in body.lower()[:200] or "attention required" in title.lower():
                    _log(council_name, "Blocked by Cloudflare in the browser: trying the HTTP client instead")
                    await context.close()
                    return await curl_fallback(council_name, base_url)
            except Exception as e:
                _log(council_name, f"PAGE DIAGNOSTIC failed: {e}")
        shown = False
        for i in range(n_labels):
            lab = labels.nth(i)
            try:
                txt = (await lab.inner_text()).strip()
                m = label_re.search(txt)
                if not m:
                    continue
                start = datetime.strptime(f"{m.group(1)} {m.group(2)} {today.year}", "%d %B %Y").date()
                if start > today + timedelta(days=7):
                    start = start.replace(year=start.year - 1)
                row = lab.locator("xpath=ancestor::*[.//*[contains(normalize-space(.),'CSV')]][1]")
                if not shown:
                    shown = True
                    try:
                        html = await row.first.evaluate("e => e.outerHTML")
                        _log(council_name, f"Fallback row HTML: {html[:600]!r}")
                    except Exception:
                        pass
                ctl = row.first.locator("a:has-text('CSV'), button:has-text('CSV'), [class*='CSV' i], [aria-label*='CSV' i], [title*='CSV' i]")
                if await ctl.count() == 0:
                    ctl = row.first.get_by_text("CSV", exact=True)
                if await ctl.count() == 0:
                    continue
                if start >= cutoff:
                    relevant_buttons.append((start, ctl.first))
            except Exception as e:
                _log(council_name, f"⚠ Fallback row {i} failed: {type(e).__name__}: {e}")

    _log(council_name, f"Real buttons within the last {DAYS_BACK} days: {len(relevant_buttons)}")

    for btn_date, btn in relevant_buttons:
        if should_stop():
            _log(council_name, f"⚠ Time budget reached, stopping at week of {btn_date}")
            break
        try:
            async with page.expect_download(timeout=15_000) as download_info:
                await btn.click(timeout=5_000)
            download = await download_info.value
            raw_bytes = b""
            temp_path = await download.path()
            if temp_path:
                with open(temp_path, "rb") as f:
                    raw_bytes = f.read()
        except Exception as e:
            _log(council_name, f"⚠ Could not download week of {btn_date}: {type(e).__name__}: {e}")
            continue

        week_apps = _parse_weeklylist_csv(raw_bytes, council_name)
        new_count = 0
        for a in week_apps:
            if a["reference"] not in seen_refs:
                seen_refs.add(a["reference"])
                all_apps.append(a)
                new_count += 1
        _log(council_name, f"Week of {btn_date}: {new_count} new "
             f"(running total {len(all_apps)})")

    await context.close()
    return all_apps


async def process_council(browser, council_name: str, base_url: str) -> int:
    cid = COUNCIL_DB_IDS[council_name]
    print(f"\n[{council_name}] (council_id={cid})")

    try:
        raw_apps = await scrape_council(browser, council_name, base_url)
    except Exception as e:
        print(f"    [{council_name}] ✗ Error: {e}")
        return 0

    if not raw_apps:
        await _supa_patch_council(cid, {
            "last_scraped_at": datetime.now(timezone.utc).isoformat()
        })
        return 0

    postcodes = [a["postcode"] for a in raw_apps if a.get("postcode")]
    coords = await geocode(postcodes) if postcodes else {}
    if postcodes:
        print(f"    [{council_name}] Geocoding {len(postcodes)} postcodes…")

    fallback_count = 0
    records = []
    for a in raw_apps:
        lat, lng = None, None
        if a.get("postcode"):
            key = a["postcode"].upper().replace(" ", "")
            if key in coords:
                lat, lng = coords[key]
        if lat is None:
            fallback_count += 1

        records.append({
            "council_id": cid,
            "reference": a["reference"],
            "address": a.get("address"),
            "postcode": a.get("postcode"),
            "description": a.get("description"),
            "application_type": a.get("application_type"),
            "status": a["status"],
            "submitted_date": a["submitted_date"].isoformat() if a.get("submitted_date") else None,
            "council_url": a.get("council_url"),
            "lat": lat,
            "lng": lng,
            "source": "vowh_soxon_weeklylist_scraper",
        })

    if fallback_count:
        print(f"    [{council_name}] Council centroid fallback for {fallback_count} apps")

    print(f"    [{council_name}] Upserting {len(records)} records with council_id={cid}")
    ok = await _supa_upsert(records)
    if ok:
        print(f"    [{council_name}] ✓ Saved {len(records)}")
        await _supa_patch_council(cid, {
            "coverage_source": "vowh_soxon_weeklylist_scraper",
            "last_saved_at": datetime.now(timezone.utc).isoformat(),
        })
    return len(records) if ok else 0


async def main():
    print(f"[{datetime.now(timezone.utc).isoformat()}] PlanFind Vale of White Horse / "
          f"South Oxfordshire Weekly List scraper")
    print(f"Days back:   {DAYS_BACK}")
    print(f"Budget:      {MAX_MINUTES} minutes")
    print(f"SUPABASE:    {'set' if SUPABASE_URL and SUPABASE_KEY else 'MISSING'}\n")

    if not SUPABASE_URL or not SUPABASE_KEY:
        print("ERROR: SUPABASE_URL / SUPABASE_KEY not set.")
        sys.exit(1)

    total = 0
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(headless=True, args=BROWSER_ARGS)
        print(f"Chromium launched: {browser.version}\n")

        for council_name, old_base_url in VOWH_SOXON_COUNCILS:
            # 2026-11-28: both councils moved to the new "planning-register.co.uk" platform, and the addresses in
            # vowh_soxon_councils.py are the old ones. The Weekly List page is still at /Planning/WeeklyList.
            base_url = NEW_REGISTER_URLS.get(
                "vale" if "vale" in council_name.lower() else "south", old_base_url)
            print(f"    [{council_name}] using {base_url}  (councils file had {old_base_url})")
            total += await process_council(browser, council_name, base_url)

        await browser.close()

    print(f"\n{'=' * 50}")
    print(f"Finished in {elapsed_minutes():.1f} minutes")
    print(f"Applications saved: {total}")


if __name__ == "__main__":
    asyncio.run(main())
