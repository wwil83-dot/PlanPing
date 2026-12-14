#!/usr/bin/env python3
"""
PlanFind - getApplications 403 diagnostic (2026-12-14). Replaces the old isolation diagnostic; run it with the existing
job `getapplications_isolation_diagnostic`.

Since 4 Dec every getApplications council answers HTTP 403 to the in-page weekly-list fetch. The scraper sends a fixed
"Chrome/124" user agent, but the Chromium Playwright installs now is v151, so the user agent and the browser's own
client-hint headers disagree - a classic bot-detection tell. This opens ONE council at a time, three ways, and prints
what each way gets back, so we can see which (if any) is let through:
  A  the scraper's current settings (fixed Chrome/124 user agent)
  B  Playwright's own default user agent (matches the real browser version)
  C  an explicit user agent built from the real browser version
"""
import asyncio
import os
import re
from urllib.parse import urlparse

from playwright.async_api import async_playwright

COUNCILS = [
    ("Hackney", "https://developmentandhousing.hackney.gov.uk"),
    ("Liverpool", "https://lar.liverpool.gov.uk"),
]
WEEK = None  # set below


def monday_str():
    from datetime import date, timedelta
    d = date.today()
    d -= timedelta(days=d.weekday())
    return d.strftime("%d-%m-%Y")


UA_124 = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
          "Chrome/124.0.0.0 Safari/537.36")


async def try_one(browser, label, base, ctx_opts):
    ctx = await browser.new_context(**ctx_opts)
    page = await ctx.new_page()
    out = {"label": label}
    try:
        resp = await page.goto(f"{base}/planning/index.html?fa=getApplications", wait_until="domcontentloaded", timeout=45_000)
        out["goto_status"] = resp.status if resp else None
        try:
            await page.wait_for_load_state("networkidle", timeout=15_000)
        except Exception:
            pass
        out["title"] = (await page.title())[:80]
        out["url"] = page.url
        out["cookies"] = [c["name"] for c in await ctx.cookies()]
        out["navigator_ua"] = await page.evaluate("navigator.userAgent")
        out["webdriver"] = await page.evaluate("navigator.webdriver")
        r = await page.evaluate("""async ({url, week}) => {
            const r = await fetch(url, {method: "POST", headers: {"Content-Type": "application/x-www-form-urlencoded"},
                body: `fa=getReceivedWeeklyList&week=${week}`, credentials: "same-origin"});
            const t = await r.text();
            return {status: r.status, len: t.length, head: t.slice(0, 160).replace(/\\s+/g, " ")};
        }""", {"url": f"{base}/planning/index.html", "week": monday_str()})
        out["fetch"] = r
    except Exception as e:
        out["error"] = str(e)[:200]
    await ctx.close()
    return out


PROXIES = [x.strip() for x in os.environ.get("GA_PROXY_URLS", "").split(",") if x.strip()]


def proxy_dict(i):
    u = urlparse(PROXIES[i % len(PROXIES)])
    d = {"server": f"http://{u.hostname}:{u.port}"}
    if u.username:
        d["username"], d["password"] = u.username, u.password or ""
    return d


async def main():
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(headless=True, args=["--no-sandbox", "--disable-dev-shm-usage"],
                                           **({"proxy": {"server": "per-context"}} if PROXIES else {}))
        ver = browser.version
        print(f"Chromium {ver}\n")
        major = ver.split(".")[0]
        ua_real = UA_124.replace("Chrome/124.0.0.0", f"Chrome/{major}.0.0.0")
        base_opts = {"viewport": {"width": 1280, "height": 900}, "locale": "en-GB", "ignore_https_errors": True}
        variants = [
            ("A current (UA Chrome/124)", {**base_opts, "user_agent": UA_124}),
            ("B Playwright default UA", dict(base_opts)),
            (f"C explicit UA Chrome/{major}", {**base_opts, "user_agent": ua_real}),
        ]
        if PROXIES:
            print(f"{len(PROXIES)} proxies configured; testing the first 3 (settings A) on each council\n")
            variants = [(f"P{i} via proxy {i}", {**base_opts, "user_agent": UA_124, "proxy": proxy_dict(i)}) for i in range(min(3, len(PROXIES)))] + variants[:1]
        else:
            print("GA_PROXY_URLS not set: direct tests only\n")
        for name, base in COUNCILS:
            print(f"=== {name} ===")
            for label, opts in variants:
                res = await try_one(browser, label, base, opts)
                print(res)
                await asyncio.sleep(20)
            print()
        await browser.close()


asyncio.run(main())
