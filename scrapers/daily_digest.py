#!/usr/bin/env python3
"""
PlanFind - daily coverage digest (2026-12-20).

Emails ONE short summary every day, whether or not anything is wrong, so a missing email itself means the digest broke.
Uses the same rules as the coverage map on the site: a covered council is Live if it saved data within 2 days,
Delayed (amber) after 4 days, Offline (red) after 10. Lists the amber and red councils with how many days since their
last save, longest first, and says how many councils saved something in the last 24 hours.

Needs SUPABASE_URL, SUPABASE_KEY, RESEND_API_KEY, FROM_EMAIL, ADMIN_EMAIL (the same secrets council_health already uses).
DRY_RUN=1 prints the email instead of sending it.
"""
import asyncio
import html as _html
import os
import sys
from datetime import date, datetime, timezone

import httpx

SUPABASE_URL = os.environ.get("SUPABASE_URL", "")
SUPABASE_KEY = os.environ.get("SUPABASE_KEY", "")
RESEND_API_KEY = os.environ.get("RESEND_API_KEY", "")
FROM_EMAIL = os.environ.get("FROM_EMAIL", "")
ADMIN_EMAIL = os.environ.get("ADMIN_EMAIL", "")
DRY_RUN = os.environ.get("DRY_RUN", "0") == "1"

DELAYED_DAYS = 4     # the map uses 3, but the 3-day getapplications councils would show amber on every off-day, so the email waits one more day (2026-12-28)
OFFLINE_DAYS = 10
MAX_LISTED = 40      # per colour, so a bad day does not produce a huge email


def _h():
    return {"apikey": SUPABASE_KEY, "Authorization": f"Bearer {SUPABASE_KEY}"}


async def fetch_councils() -> list[dict]:
    async with httpx.AsyncClient(timeout=30) as c:
        r = await c.get(
            f"{SUPABASE_URL}/rest/v1/councils",
            params={
                "select": "name,slug,coverage_source,last_saved_at,portal_url",
                "active": "eq.true",
                "coverage_source": "not.in.(pending,none,manual_link)",
                "last_saved_at": "not.is.null",
                "order": "last_saved_at.asc",
                "limit": "1000",
            },
            headers=_h(),
        )
        r.raise_for_status()
        return r.json()


def classify(councils: list[dict], today: date, now: datetime) -> dict:
    live, amber, red, saved_24h = [], [], [], 0
    for c in councils:
        ts = datetime.fromisoformat(c["last_saved_at"].replace("Z", "+00:00"))
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=timezone.utc)
        days = (today - ts.date()).days
        c = {**c, "days": days}
        if (now - ts).total_seconds() <= 86400:
            saved_24h += 1
        if days >= OFFLINE_DAYS:
            red.append(c)
        elif days >= DELAYED_DAYS:
            amber.append(c)
        else:
            live.append(c)
    red.sort(key=lambda x: -x["days"])
    amber.sort(key=lambda x: -x["days"])
    return {"live": live, "amber": amber, "red": red, "saved_24h": saved_24h, "total": len(councils)}


def _rows(items: list[dict]) -> str:
    out = []
    for c in items[:MAX_LISTED]:
        name = _html.escape(c["name"])
        link = c.get("portal_url")
        if link:
            name = f'<a href="{_html.escape(link)}">{name}</a>'
        out.append(
            f'<tr><td style="padding:4px 10px">{name}</td>'
            f'<td style="padding:4px 10px;text-align:right">{c["days"]} days</td>'
            f'<td style="padding:4px 10px;color:#777">{_html.escape(c.get("coverage_source") or "")}</td></tr>'
        )
    if len(items) > MAX_LISTED:
        out.append(f'<tr><td colspan="3" style="padding:4px 10px;color:#777">and {len(items) - MAX_LISTED} more</td></tr>')
    return "".join(out)


def build_email(s: dict, today: date) -> tuple[str, str]:
    subject = f"PlanFind daily: {len(s['live'])} live, {len(s['amber'])} amber, {len(s['red'])} red"
    parts = [
        '<div style="font-family:Arial,sans-serif;max-width:640px;font-size:14px">',
        f"<h2 style='margin-bottom:4px'>PlanFind coverage, {today.strftime('%A %-d %B')}</h2>",
        f"<p><b>{s['saved_24h']} of {s['total']}</b> covered councils saved data in the last 24 hours. "
        f"{len(s['live'])} live, {len(s['amber'])} amber (4+ days), {len(s['red'])} red (10+ days).</p>",
    ]
    if s["red"]:
        parts.append(f"<h3 style='color:#b3261e'>Red: no data for 10+ days</h3><table>{_rows(s['red'])}</table>")
    if s["amber"]:
        parts.append(f"<h3 style='color:#b26a00'>Amber: no data for 4 to 9 days</h3><table>{_rows(s['amber'])}</table>")
    if not s["red"] and not s["amber"]:
        parts.append("<p>Everything is live.</p>")
    parts.append("<p style='color:#777;font-size:12px'>Sent by the daily_digest job on GitHub Actions. "
                 "If this email does not arrive one morning, the digest job itself has failed: check the Actions tab.</p></div>")
    return subject, "".join(parts)


async def send(subject: str, body: str):
    async with httpx.AsyncClient(timeout=30) as c:
        r = await c.post(
            "https://api.resend.com/emails",
            headers={"Authorization": f"Bearer {RESEND_API_KEY}", "Content-Type": "application/json"},
            json={"from": FROM_EMAIL, "to": ADMIN_EMAIL, "subject": subject, "html": body},
        )
    if r.status_code not in (200, 201):
        print(f"x Could not send the digest: HTTP {r.status_code}: {r.text[:300]}")
        sys.exit(1)
    print(f"ok Digest sent to {ADMIN_EMAIL}: {subject}")


async def main():
    if not SUPABASE_URL or not SUPABASE_KEY:
        print("ERROR: set SUPABASE_URL and SUPABASE_KEY")
        sys.exit(1)
    if not DRY_RUN and not (RESEND_API_KEY and FROM_EMAIL and ADMIN_EMAIL):
        print("ERROR: set RESEND_API_KEY, FROM_EMAIL and ADMIN_EMAIL")
        sys.exit(1)
    councils = await fetch_councils()
    s = classify(councils, date.today(), datetime.now(timezone.utc))
    subject, body = build_email(s, date.today())
    print(subject)
    for label in ("red", "amber"):
        for c in s[label][:MAX_LISTED]:
            print(f"  {label}: {c['name']} ({c['days']} days, {c.get('coverage_source')})")
    if DRY_RUN:
        print("DRY_RUN: nothing sent.")
        return
    await send(subject, body)


if __name__ == "__main__":
    asyncio.run(main())
