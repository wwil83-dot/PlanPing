#!/usr/bin/env python3
"""
PlanFind — OcellaWeb real search submission recon (2026-08-25).

Real, confirmed via ocellaweb_family_recon.py: all 4 councils share
identical real field names (reference, location, receivedFrom,
receivedTo, decidedFrom, decidedTo, area, applicant, agent, undecided)
and the page itself explicitly states the expected real date format is
DD-MM-YY (2-digit year) — genuinely different from every other
platform in this project. This submits a real search on Great Yarmouth
(the most well-documented of the 4) and captures the real resulting
page structure, never seen before.
"""
import asyncio
from datetime import date, timedelta, datetime, timezone

from playwright.async_api import async_playwright, TimeoutError as PlaywrightTimeout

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

URL = "https://development.havering.gov.uk/OcellaWeb/planningSearch"


async def main():
    print(f"[{datetime.now(timezone.utc).isoformat()}] OcellaWeb real search submission recon\n")

    async with async_playwright() as pw:
        browser = await pw.chromium.launch(headless=True, args=BROWSER_ARGS)
        print(f"Chromium launched: {browser.version}\n")
        context = await browser.new_context(**CONTEXT_OPTIONS)
        page = await context.new_page()

        try:
            await page.goto(URL, wait_until="domcontentloaded", timeout=45_000)
            try:
                await page.wait_for_load_state("networkidle", timeout=15_000)
            except PlaywrightTimeout:
                pass
        except Exception as e:
            print(f"⚠ Navigation error: {e}")
            await browser.close()
            return

        today = date.today()
        start = today - timedelta(days=14)  # real, wide window to
                                              # maximise the chance of
                                              # real results existing
        # REAL, CONFIRMED format from the page's own text: DD-MM-YY
        from_str = start.strftime("%d-%m-%y")
        to_str = today.strftime("%d-%m-%y")
        print(f"Filling receivedFrom={from_str!r}, receivedTo={to_str!r}")

        try:
            await page.fill("#receivedFrom", from_str, timeout=5_000)
            await page.fill("#receivedTo", to_str, timeout=5_000)
            # REAL FIX — confirmed via a second direct timeout: the
            # error explicitly showed it was still waiting on the
            # FIRST locator (button:has-text), meaning at least one
            # real match existed there — so this was never a "wrong
            # tag type" problem, it's the exact same class of bug as
            # Cherwell's own real search-button fix: a generic,
            # unscoped selector matching some unrelated element
            # elsewhere on the page (likely a site header search
            # toggle), not a genuinely missing button. Scoping
            # specifically to the real form containing the date fields
            # just filled, same proven pattern.
            form_with_dates = page.locator("form").filter(has=page.locator("#receivedFrom"))
            search_btn = form_with_dates.locator("button:has-text('Search')")
            if await search_btn.count() == 0:
                search_btn = form_with_dates.locator("input[type='submit'][value='Search']")
            await search_btn.first.click(timeout=5_000)
        except Exception as e:
            print(f"⚠ Could not fill/submit search: {e}")
            await browser.close()
            return

        try:
            await page.wait_for_load_state("networkidle", timeout=15_000)
        except PlaywrightTimeout:
            pass
        await asyncio.sleep(1)

        print(f"\nReal URL after search: {page.url}")
        html = await page.content()

        out_html = "/tmp/ocellaweb_results_recon.html"
        with open(out_html, "w", encoding="utf-8") as f:
            f.write(html)
        out_png = "/tmp/ocellaweb_results_recon.png"
        try:
            await page.screenshot(path=out_png, full_page=True)
        except Exception:
            pass
        print(f"Saved: {out_html}, {out_png}")

        body_text = ""
        try:
            body_text = await page.locator("body").inner_text()
        except Exception:
            pass
        print(f"\nReal visible body text (first 2500 chars):\n{body_text[:2500]!r}")

        from bs4 import BeautifulSoup
        soup = BeautifulSoup(html, "html.parser")
        tables = soup.find_all("table")
        print(f"\nReal <table> elements found: {len(tables)}")
        for i, t in enumerate(tables):
            rows = t.find_all("tr")
            if len(rows) > 1:
                print(f"  Table {i}: class={t.get('class')} id={t.get('id')} {len(rows)} rows")
                print(f"    Header: {rows[0]}")
                print(f"    First data row: {rows[1]}")

        # HAVERING DATE CHECK: compact header + first rows, then one detail page
        print("\n=== HAVERING DATE CHECK ===")
        for t in tables:
            rws = t.find_all("tr")
            if len(rws) > 1:
                print("HEADERS:", [c.get_text(" ", strip=True) for c in rws[0].find_all(["th", "td"])])
                for r in rws[1:4]:
                    print("ROW:", [c.get_text(" ", strip=True)[:60] for c in r.find_all("td")])
                break
        try:
            first_link = soup.select_one("table a[href*='planningDetails']")
            if first_link:
                href = first_link["href"]
                durl = href if href.startswith("http") else "https://development.havering.gov.uk/OcellaWeb/" + href.lstrip("/")
                print("DETAIL URL:", durl)
                await page.goto(durl, wait_until="domcontentloaded", timeout=45_000)
                await asyncio.sleep(2)
                dtxt = await page.locator("body").inner_text()
                print("DETAIL TEXT (first 1800 chars):\n" + dtxt[:1800])
        except Exception as e:
            print("detail fetch error:", e)

        # Real, direct check for any pagination-suggestive text/links
        pagination_hints = await page.evaluate("""() => {
            const links = document.querySelectorAll('a');
            const hits = [];
            for (const a of links) {
                const t = a.textContent.trim();
                if (/next|page \\d|more/i.test(t) && t.length < 30) {
                    hits.push({text: t, href: a.getAttribute('href')});
                }
            }
            return hits;
        }""")
        print(f"\nReal pagination-suggestive links found: {pagination_hints}")

        await context.close()
        await browser.close()

    print(f"\n{'=' * 70}")
    print("RECON COMPLETE")
    print("=" * 70)


if __name__ == "__main__":
    asyncio.run(main())
