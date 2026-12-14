#!/usr/bin/env python3
"""
PlanFind - Rushmoor weekly-list diagnostic (2026-12-14). Uses the existing job `getapplications_isolation_diagnostic`.

The weekly list form for Rushmoor works in a normal browser, but from the runner (a DigitalOcean address) the page times out,
so the scraper finds no week dropdown. This opens the form directly, then through the first four UK proxies, and prints what each
gets: HTTP status, page title, and whether the week dropdown is there.
"""
import asyncio
import os
from urllib.parse import urlparse

from playwright.async_api import async_playwright

URL = "https://publicaccess.rushmoor.gov.uk/online-applications/search.do?action=weeklyList&searchType=Application"
PROXIES = [x.strip() for x in os.environ.get("GA_PROXY_URLS", "").split(",") if x.strip()]


def proxy_dict(i):
    u = urlparse(PROXIES[i % len(PROXIES)])
    d = {"server": f"http://{u.hostname}:{u.port}"}
    if u.username:
        d["username"], d["password"] = u.username, u.password or ""
    return d


async def attempt(browser, label, proxy):
    opts = {"viewport": {"width": 1280, "height": 900}, "locale": "en-GB", "ignore_https_errors": True}
    if proxy:
        opts["proxy"] = proxy
    ctx = await browser.new_context(**opts)
    page = await ctx.new_page()
    out = {"label": label}
    try:
        resp = await page.goto(URL, wait_until="domcontentloaded", timeout=45_000)
        out["status"] = resp.status if resp else None
        # the portal may show a short "Security Check" page first and then redirect: wait for it to settle
        for _ in range(4):
            try:
                await page.wait_for_load_state("networkidle", timeout=20_000)
            except Exception:
                pass
            await asyncio.sleep(6)
            try:
                out["title"] = (await page.title())[:80]
                out["url"] = page.url
                out["selects"] = await page.evaluate(
                    "[...document.querySelectorAll('select')].map(s => (s.name||s.id) + ': ' + ((s.options[0]||{}).text||'') + ' (' + s.options.length + ' options)')")
                out["body_start"] = (await page.evaluate("document.body ? document.body.innerText.slice(0, 120) : ''")).replace("\n", " ")
                if out["selects"] or "security" not in out["title"].lower():
                    break
            except Exception as e:
                out["note"] = str(e)[:80]
    except Exception as e:
        out["error"] = str(e)[:160]
    await ctx.close()
    return out


async def main():
    async with async_playwright() as pw:
        args = ["--no-sandbox", "--disable-dev-shm-usage"]
        b = await pw.chromium.launch(headless=True, args=args)
        print(f"Chromium {b.version}\n")
        print(await attempt(b, "direct", None))
        await b.close()
        if not PROXIES:
            print("GA_PROXY_URLS not set")
            return
        b = await pw.chromium.launch(headless=True, args=args, proxy={"server": "per-context"})
        for i in range(min(4, len(PROXIES))):
            await asyncio.sleep(10)
            print(await attempt(b, f"proxy {i}", proxy_dict(i)))
        await b.close()


asyncio.run(main())
