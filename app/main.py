"""
PlanPing — FastAPI backend
Run with: uvicorn app.main:app --reload
"""
import os
import re
import asyncio
import csv
import io
import markdown as _markdown_lib
from datetime import datetime, date, timedelta, timezone
from typing import Optional
from jinja2 import Environment, FileSystemLoader

from fastapi import FastAPI, Request, Form, HTTPException, BackgroundTasks
from fastapi.responses import HTMLResponse, StreamingResponse, JSONResponse, PlainTextResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.middleware.gzip import GZipMiddleware

from app.db import get_db, lifespan
from app.geocode import postcode_lookup
from app.worktype import WORK_TYPES  # trends: work-type labels
from app.leads import router as leads_router  # trade-leads: /patch-checker (added 2026-11-15)

app = FastAPI(lifespan=lifespan, title="PlanPing")
app.mount("/static", StaticFiles(directory="app/static"), name="static")
app.include_router(leads_router)

# ---------------------------------------------------------------------
# Bandwidth protection — ADDED 2026-10-17. Render's request log showed
# ~70% of traffic was declared crawlers (AhrefsBot, SemrushBot,
# Bytespider, PetalBot...) walking /application/<id> pages, plus
# browser-disguised scrapers, ~15 GB/month in total. Three cheap fixes:
#   1. Refuse SEO/junk crawlers outright (tiny 403, no DB query).
#      robots.txt asks them to stop too, but Bytespider and others
#      ignore it. /robots.txt and /sitemap.xml stay open to everyone so
#      well-behaved bots can still read the rules.
#   2. gzip responses (the 63 KB /find-a-professional pages shrink most).
#   3. Cache-Control on public pages, so a CDN (e.g. Cloudflare in front
#      of Render) and browsers can reuse them instead of re-fetching.
# Add more user-agent fragments without a code change by setting the
# EXTRA_BLOCKED_UAS env var on Render (comma-separated).
# ---------------------------------------------------------------------
_BLOCKED_UA_SUBSTRINGS = (
    "ahrefsbot", "semrushbot", "bytespider", "petalbot", "mj12bot",
    "dotbot", "dataforseobot", "blexbot", "barkrowler", "serpstatbot",
    # 2026-11-27: AI-training / bulk crawlers that were ~40% of requests
    "meta-externalagent", "amazonbot", "ccbot",
) + tuple(
    s.strip().lower()
    for s in os.environ.get("EXTRA_BLOCKED_UAS", "").split(",") if s.strip()
)

# Exact IPs or prefixes ("192.236.") to refuse, set on Render as EXTRA_BLOCKED_IPS (comma-separated).
_BLOCKED_IPS = tuple(
    s.strip() for s in os.environ.get("EXTRA_BLOCKED_IPS", "").split(",") if s.strip()
)

# Simple per-IP rate limit (per worker, in memory). A person browsing never gets near this;
# scrapers walking /application/<id> do. Search engines are exempt.
import time as _time
from collections import deque as _deque
_RATE_LIMIT = int(os.environ.get("RATE_LIMIT_PER_MIN", "90"))
_RATE_EXEMPT_UAS = ("googlebot", "bingbot", "duckduckbot", "applebot", "facebookexternalhit")
_rate_hits: dict = {}
_rate_last_clean = 0.0


def _rate_limited(ip: str) -> bool:
    global _rate_last_clean
    now = _time.monotonic()
    q = _rate_hits.get(ip)
    if q is None:
        q = _rate_hits[ip] = _deque()
    q.append(now)
    while q and now - q[0] > 60:
        q.popleft()
    if now - _rate_last_clean > 300:           # drop idle IPs now and then
        _rate_last_clean = now
        for k in [k for k, v in _rate_hits.items() if not v or now - v[-1] > 120]:
            _rate_hits.pop(k, None)
    return len(q) > _RATE_LIMIT


_CACHEABLE_PREFIXES = ("/application/", "/council/", "/towns/", "/guides/")


@app.middleware("http")
async def _bandwidth_policy(request: Request, call_next):
    path = request.url.path
    if path != "/robots.txt" and not path.startswith("/sitemap"):
        ua = (request.headers.get("user-agent") or "").lower()
        if ua and any(s in ua for s in _BLOCKED_UA_SUBSTRINGS):
            return Response(content="Forbidden", status_code=403,
                            media_type="text/plain",
                            headers={"Cache-Control": "no-store"})

    ip = request.client.host if request.client else ""
    if ip and not path.startswith("/static/") and path != "/robots.txt" and not path.startswith("/sitemap"):
        if _BLOCKED_IPS and any(ip == b or (b.endswith(".") and ip.startswith(b)) for b in _BLOCKED_IPS):
            return Response(content="Forbidden", status_code=403, media_type="text/plain",
                            headers={"Cache-Control": "no-store"})
        ua_l = (request.headers.get("user-agent") or "").lower()
        if not any(x in ua_l for x in _RATE_EXEMPT_UAS) and _rate_limited(ip):
            return Response(content="Too many requests", status_code=429, media_type="text/plain",
                            headers={"Retry-After": "60", "Cache-Control": "no-store"})

    response = await call_next(request)

    if (request.method == "GET" and response.status_code == 200
            and "cache-control" not in response.headers):
        if path.startswith(_CACHEABLE_PREFIXES):
            response.headers["Cache-Control"] = "public, max-age=300, s-maxage=1800"
        elif path.startswith("/static/"):
            # pictures and fonts rarely change: let browsers/CDN keep them a week.
            # CSS/JS stay at one hour so style edits show up quickly.
            if path.lower().endswith((".webp", ".png", ".jpg", ".jpeg", ".svg", ".ico", ".woff", ".woff2")):
                response.headers["Cache-Control"] = "public, max-age=604800"
            else:
                response.headers["Cache-Control"] = "public, max-age=3600"
    return response


# Added after the policy middleware above, so it wraps it (outermost).
app.add_middleware(GZipMiddleware, minimum_size=1000)


@app.get("/googled05728f4001c6ecf.html", response_class=PlainTextResponse)
async def google_verification():
    return "google-site-verification: googled05728f4001c6ecf.html"


_jinja = Environment(loader=FileSystemLoader("app/templates"), autoescape=True)


def render(template: str, ctx: dict) -> HTMLResponse:
    return HTMLResponse(_jinja.get_template(template).render(**ctx))


_HOMEPAGE_STATS_CACHE: dict = {"council_count": None, "app_count": None, "cached_at": None}
_HOMEPAGE_STATS_CACHE_TTL = timedelta(minutes=15)


async def _get_cached_homepage_stats(db) -> tuple[int, int]:
    now = datetime.now(timezone.utc)
    cached_at = _HOMEPAGE_STATS_CACHE["cached_at"]
    if (cached_at is not None
            and now - cached_at < _HOMEPAGE_STATS_CACHE_TTL):
        return _HOMEPAGE_STATS_CACHE["council_count"], _HOMEPAGE_STATS_CACHE["app_count"]

    council_count = await db.fetchval("""
        SELECT COUNT(*) FROM councils c
        WHERE c.active = true
        AND c.coverage_source NOT IN ('pending', 'none', 'manual_link')
        AND EXISTS (
            SELECT 1 FROM planning_applications pa
            WHERE pa.council_id = c.id
        )
    """)
    app_count = await db.fetchval(
        "SELECT COUNT(*) FROM planning_applications"
    )
    _HOMEPAGE_STATS_CACHE["council_count"] = council_count
    _HOMEPAGE_STATS_CACHE["app_count"] = app_count
    _HOMEPAGE_STATS_CACHE["cached_at"] = now
    return council_count, app_count


@app.get("/", response_class=HTMLResponse)
async def index(request: Request):
    async with get_db() as db:
        council_count, app_count = await _get_cached_homepage_stats(db)
    return render("index.html", {
        "request": request,
        "council_count": council_count,
        "app_count": app_count,
    })


@app.get("/postcode-search", response_class=HTMLResponse)
async def postcode_search_page(request: Request):
    return render("postcode_search.html", {"request": request})


def _normalize_keyword(keyword: Optional[str]) -> Optional[str]:
    keyword = keyword.strip() if keyword else ""
    return keyword or None


def _parse_date_param(value: Optional[str]) -> Optional[date]:
    value = value.strip() if value else ""
    if not value:
        return None
    try:
        return date.fromisoformat(value)
    except ValueError:
        return None


SORT_OPTIONS = {
    "date_desc": "a.submitted_date DESC NULLS LAST, an.distance_miles",
    "date_asc": "a.submitted_date ASC NULLS LAST, an.distance_miles",
    "distance": "an.distance_miles, a.submitted_date DESC NULLS LAST",
}
DEFAULT_SORT = "date_desc"

TAG_SORT_OPTIONS = {
    "date_desc": "a.submitted_date DESC NULLS LAST",
    "date_asc": "a.submitted_date ASC NULLS LAST",
}


def _resolve_sort_order(sort: Optional[str]) -> str:
    return SORT_OPTIONS.get(sort, SORT_OPTIONS[DEFAULT_SORT])


def _widen_days_for_date_range(days: int, date_from: Optional[date]) -> int:
    if date_from is None:
        return days
    widened = (date.today() - date_from).days
    return max(days, widened)


async def _fetch_applications(db, lat: float, lng: float, radius: float, days: int,
                               status: Optional[str] = None,
                               app_type: Optional[str] = None,
                               keyword: Optional[str] = None,
                               sort: Optional[str] = None,
                               date_from: Optional[date] = None,
                               date_to: Optional[date] = None) -> list[dict]:
    status = status or None
    app_type = app_type or None
    keyword = _normalize_keyword(keyword)

    effective_days = _widen_days_for_date_range(days, date_from)
    order_by = _resolve_sort_order(sort)

    rows = await db.fetch(f"""
        SELECT
            a.id, a.reference, a.address, a.postcode,
            a.description, a.application_type, a.status,
            a.submitted_date, a.decision_date, a.council_url,
            a.lat, a.lng, a.geocode_quality,
            c.name AS council_name, c.slug AS council_slug,
            c.coverage_source,
            an.distance_miles
        FROM applications_near($1, $2, $3, $4) an
        JOIN planning_applications a ON a.id = an.application_id
        JOIN councils c ON c.id = a.council_id
        WHERE ($5::text IS NULL OR a.status = $5)
        AND ($6::text IS NULL OR a.description ILIKE '%' || $6 || '%'
                              OR a.address ILIKE '%' || $6 || '%')
        AND ($7::date IS NULL OR a.submitted_date >= $7)
        AND ($8::date IS NULL OR a.submitted_date <= $8)
        ORDER BY {order_by}
    """, lat, lng, radius, effective_days, status, keyword, date_from, date_to)

    applications = [dict(r) for r in rows]
    for a in applications:
        a["distance_miles"] = round(a["distance_miles"], 1)
        a["type_badge"] = _type_badge(a.get("application_type", ""), a.get("reference", ""))
        a["is_major"] = _is_major(a.get("application_type", ""), a.get("reference", ""))
        a["status_class"] = _status_class(a.get("status", ""))
        a["days_ago"] = _days_ago(a.get("submitted_date"))

    if app_type:
        applications = [a for a in applications if a["type_badge"] == app_type]

    _add_date_availability_flag(applications)
    return applications


TAG_META = {
    "large_site": {
        "title": "Large Site Developments",
        "intro": "Applications describing a significant number of dwellings/units, "
                  "a site measured in hectares, or explicitly flagged as a major "
                  "development.",
    },
    "farm_diversification": {
        "title": "Farm Diversification",
        "intro": "Agricultural or rural sites being converted, diversified, or put "
                  "to a new use — barn conversions, farm shops, holiday lets, and "
                  "similar.",
    },
    "commercial_conversion": {
        "title": "Commercial-to-Residential Conversion",
        "intro": "Offices, shops, retail units, or warehouses being converted to "
                  "residential use, including Permitted Development (Class MA/O) "
                  "prior approvals.",
    },
}


async def _fetch_tagged_applications(db, tag: str, status: Optional[str] = None,
                                      council_slug: Optional[str] = None,
                                      keyword: Optional[str] = None,
                                      sort: Optional[str] = None,
                                      date_from: Optional[date] = None,
                                      date_to: Optional[date] = None,
                                      limit: int = 200) -> list[dict]:
    keyword = _normalize_keyword(keyword)
    order_by = TAG_SORT_OPTIONS.get(sort, TAG_SORT_OPTIONS["date_desc"])

    rows = await db.fetch(f"""
        SELECT
            a.id, a.reference, a.address, a.postcode,
            a.description, a.application_type, a.status,
            a.submitted_date, a.decision_date, a.council_url,
            c.name AS council_name, c.slug AS council_slug
        FROM planning_applications a
        JOIN councils c ON c.id = a.council_id
        WHERE a.tags @> ARRAY[$1]::text[]
        AND ($2::text IS NULL OR a.status = $2)
        AND ($3::text IS NULL OR c.slug = $3)
        AND ($4::text IS NULL OR a.description ILIKE '%' || $4 || '%'
                              OR a.address ILIKE '%' || $4 || '%')
        AND ($5::date IS NULL OR a.submitted_date >= $5)
        AND ($6::date IS NULL OR a.submitted_date <= $6)
        ORDER BY {order_by}
        LIMIT $7
    """, tag, status, council_slug, keyword, date_from, date_to, limit)

    applications = [dict(r) for r in rows]
    for a in applications:
        a["type_badge"] = _type_badge(a.get("application_type", ""), a.get("reference", ""))
        a["is_major"] = _is_major(a.get("application_type", ""), a.get("reference", ""))
        a["status_class"] = _status_class(a.get("status", ""))
        a["days_ago"] = _days_ago(a.get("submitted_date"))

    _add_date_availability_flag(applications)
    return applications


async def _fetch_tag_council_options(db, tag: str) -> list[dict]:
    rows = await db.fetch("""
        SELECT DISTINCT c.name, c.slug
        FROM planning_applications a
        JOIN councils c ON c.id = a.council_id
        WHERE a.tags @> ARRAY[$1]::text[]
        ORDER BY c.name
    """, tag)
    return [dict(r) for r in rows]


STATUS_FILTER_OPTIONS = ["pending", "approved", "refused", "withdrawn"]
TYPE_FILTER_OPTIONS = ["householder", "full", "outline", "listed", "tree",
                       "advert", "prior", "major", "other"]

COUNCILS_WITHOUT_DATE_DATA = {
    # 2026-11-20: SQL audit - these councils' scrapers have never stored a submitted date (every row is NULL)
    "Bridgend County Borough Council",
    "Dudley Metropolitan Borough Council",
    "Fylde Council",
    "Herefordshire Council",
    "Kirklees Council",
    "London Borough of Havering",
    "Pembrokeshire County Council",
    "Redcar and Cleveland Borough Council",
    "Walsall Metropolitan Borough Council",
}


def _add_date_availability_flag(applications: list[dict]) -> None:
    for a in applications:
        a["date_unavailable_note"] = (
            a.get("submitted_date") is None
            and a.get("council_name") in COUNCILS_WITHOUT_DATE_DATA
        )



@app.get("/search", response_class=HTMLResponse)
async def search(request: Request, postcode: str, radius: float = 1.0, days: int = 30,
                  status: Optional[str] = None, app_type: Optional[str] = None,
                  keyword: Optional[str] = None, sort: Optional[str] = None,
                  date_from: Optional[str] = None, date_to: Optional[str] = None):
    postcode = postcode.strip().upper()
    location = await postcode_lookup(postcode)
    date_from_parsed = _parse_date_param(date_from)
    date_to_parsed = _parse_date_param(date_to)

    if not location:
        async with get_db() as db:
            council_count, app_count = await _get_cached_homepage_stats(db)
        return render("index.html", {
            "request": request,
            "error": f"Could not find postcode '{postcode}'. Please check and try again.",
            "postcode": postcode,
            "council_count": council_count,
            "app_count": app_count,
        })

    lat, lng = location["lat"], location["lng"]
    council_name = location.get("council", "")

    async with get_db() as db:
        applications = await _fetch_applications(
            db, lat, lng, radius, days, status, app_type, keyword,
            sort, date_from_parsed, date_to_parsed,
        )

        council = await db.fetchrow("""
            SELECT id, name, slug, coverage_source, portal_url, system
            FROM councils
            WHERE name ILIKE $1
               OR name ILIKE $2
            LIMIT 1
        """, f"%{council_name}%", f"{council_name}%")

    map_markers = [
        {
            "id": a["id"],
            "lat": a["lat"],
            "lng": a["lng"],
            "reference": a.get("reference") or "",
            "address": a.get("address") or "",
            "is_centroid": a.get("geocode_quality") == "centroid",
        }
        for a in applications
        if a.get("lat") is not None and a.get("lng") is not None
    ]

    coverage = _coverage_message(council, council_name)

    return render("results.html", {
        "request": request,
        "postcode": postcode,
        "radius": radius,
        "days": days,
        "status": status,
        "app_type": app_type,
        "keyword": keyword or "",
        "sort": sort or DEFAULT_SORT,
        "sort_options": SORT_OPTIONS,
        "date_from": date_from_parsed.isoformat() if date_from_parsed else "",
        "date_to": date_to_parsed.isoformat() if date_to_parsed else "",
        "status_options": STATUS_FILTER_OPTIONS,
        "type_options": TYPE_FILTER_OPTIONS,
        "applications": applications,
        "map_markers": map_markers,
        "total": len(applications),
        "lat": lat,
        "lng": lng,
        "council": dict(council) if council else None,
        "council_name": council_name,
        "coverage": coverage,
    })


@app.get("/search.csv")
async def search_csv(postcode: str, radius: float = 1.0, days: int = 30,
                      status: Optional[str] = None, app_type: Optional[str] = None,
                      keyword: Optional[str] = None, sort: Optional[str] = None,
                      date_from: Optional[str] = None, date_to: Optional[str] = None):
    postcode = postcode.strip().upper()
    location = await postcode_lookup(postcode)
    if not location:
        raise HTTPException(status_code=404, detail=f"Could not find postcode '{postcode}'")

    lat, lng = location["lat"], location["lng"]

    async with get_db() as db:
        applications = await _fetch_applications(
            db, lat, lng, radius, days, status, app_type, keyword,
            sort, _parse_date_param(date_from), _parse_date_param(date_to),
        )

    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow([
        "Reference", "Council", "Address", "Postcode", "Description",
        "Application Type", "Status", "Submitted Date", "Decision Date",
        "Distance (miles)", "Council URL",
    ])
    for a in applications:
        writer.writerow([
            a.get("reference", ""), a.get("council_name", ""),
            a.get("address", ""), a.get("postcode", ""),
            a.get("description", ""), a.get("application_type", ""),
            a.get("status", ""),
            a.get("submitted_date").isoformat() if a.get("submitted_date") else "",
            a.get("decision_date").isoformat() if a.get("decision_date") else "",
            a.get("distance_miles", ""), a.get("council_url", ""),
        ])
    buffer.seek(0)

    filename = f"planfind_{postcode.replace(' ', '')}.csv"
    return StreamingResponse(
        iter([buffer.getvalue()]),
        media_type="text/csv",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@app.get("/bulk-search", response_class=HTMLResponse)
async def bulk_search_form(request: Request):
    return render("bulk_search.html", {
        "request": request,
        "postcodes_input": "",
        "radius": 1.0,
        "days": 30,
        "submitted": False,
        "results_by_postcode": {},
        "all_applications": [],
        "errors": [],
        "total": 0,
    })


@app.post("/bulk-search", response_class=HTMLResponse)
async def bulk_search(request: Request, postcodes: str = Form(...),
                       radius: float = Form(1.0), days: int = Form(30)):
    postcode_list = [p.strip().upper() for p in postcodes.splitlines() if p.strip()][:50]

    results_by_postcode: dict[str, list[dict]] = {}
    errors: list[str] = []
    all_applications: list[dict] = []
    seen_ids: set[int] = set()

    async with get_db() as db:
        for pc in postcode_list:
            location = await postcode_lookup(pc)
            if not location:
                errors.append(pc)
                continue

            apps = await _fetch_applications(db, location["lat"], location["lng"], radius, days)
            results_by_postcode[pc] = apps

            for a in apps:
                if a["id"] not in seen_ids:
                    seen_ids.add(a["id"])
                    all_applications.append(a)

    return render("bulk_search.html", {
        "request": request,
        "postcodes_input": postcodes,
        "radius": radius,
        "days": days,
        "submitted": True,
        "results_by_postcode": results_by_postcode,
        "all_applications": all_applications,
        "errors": errors,
        "total": len(all_applications),
    })


@app.post("/bulk-search.csv")
async def bulk_search_csv(postcodes: str = Form(...), radius: float = Form(1.0), days: int = Form(30)):
    postcode_list = [p.strip().upper() for p in postcodes.splitlines() if p.strip()][:50]

    all_applications: list[dict] = []
    seen_ids: set[int] = set()

    async with get_db() as db:
        for pc in postcode_list:
            location = await postcode_lookup(pc)
            if not location:
                continue
            apps = await _fetch_applications(db, location["lat"], location["lng"], radius, days)
            for a in apps:
                if a["id"] not in seen_ids:
                    seen_ids.add(a["id"])
                    all_applications.append(a)

    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow([
        "Reference", "Council", "Address", "Postcode", "Description",
        "Application Type", "Status", "Submitted Date", "Decision Date",
        "Distance (miles)", "Council URL",
    ])
    for a in all_applications:
        writer.writerow([
            a.get("reference", ""), a.get("council_name", ""),
            a.get("address", ""), a.get("postcode", ""),
            a.get("description", ""), a.get("application_type", ""),
            a.get("status", ""),
            a.get("submitted_date").isoformat() if a.get("submitted_date") else "",
            a.get("decision_date").isoformat() if a.get("decision_date") else "",
            a.get("distance_miles", ""), a.get("council_url", ""),
        ])
    buffer.seek(0)

    return StreamingResponse(
        iter([buffer.getvalue()]),
        media_type="text/csv",
        headers={"Content-Disposition": 'attachment; filename="planfind_bulk_search.csv"'},
    )


@app.get("/street-history", response_class=HTMLResponse)
async def street_history(request: Request, q: Optional[str] = None):
    applications = []
    q_clean = (q or "").strip()

    if q_clean and len(q_clean) >= 3:
        async with get_db() as db:
            rows = await db.fetch("""
                SELECT
                    a.id, a.reference, a.address, a.postcode, a.description,
                    a.application_type, a.status, a.submitted_date, a.decision_date,
                    a.council_url, c.name AS council_name
                FROM planning_applications a
                JOIN councils c ON c.id = a.council_id
                WHERE a.address ILIKE $1
                ORDER BY a.submitted_date DESC NULLS LAST
                LIMIT 200
            """, f"%{q_clean}%")

        applications = [dict(r) for r in rows]
        for a in applications:
            a["type_badge"] = _type_badge(a.get("application_type", ""), a.get("reference", ""))
            a["status_class"] = _status_class(a.get("status", ""))
            a["days_ago"] = _days_ago(a.get("submitted_date"))

        _add_date_availability_flag(applications)

    return render("street_history.html", {
        "request": request,
        "q": q_clean,
        "applications": applications,
        "total": len(applications),
        "searched": bool(q_clean),
    })


APP_NOINDEX_AFTER_DAYS = None  # 2026-12-06: OFF. Application pages are the main source of search clicks, so none are noindexed. Set a number of days to noindex old pages with no AI summary


@app.get("/application/{app_id}", response_class=HTMLResponse)
async def application_detail(request: Request, app_id: int):
    async with get_db() as db:
        row = await db.fetchrow("""
            SELECT a.*, c.name AS council_name, c.slug AS council_slug, c.portal_url
            FROM planning_applications a
            JOIN councils c ON c.id = a.council_id
            WHERE a.id = $1
        """, app_id)
        if not row:
            raise HTTPException(404, "Application not found")

        app_data = dict(row)
        _add_date_availability_flag([app_data])

        neighbours = []
        if app_data.get("lat") and app_data.get("lng"):
            nearby = await _fetch_applications(
                db, app_data["lat"], app_data["lng"], radius=0.3, days=365
            )
            neighbours = [n for n in nearby if n["id"] != app_id][:20]

    # 2026-12-06 (SEO): old applications with no AI summary are thin pages Google has been declining to index; keep them
    # reachable but ask Google not to index them. Recent ones and any with a summary stay indexable.
    _sub = app_data.get("submitted_date")
    _thin = (APP_NOINDEX_AFTER_DAYS is not None and not app_data.get("ai_summary")
             and (_sub is None or _sub < date.today() - timedelta(days=APP_NOINDEX_AFTER_DAYS)))
    return render("application.html", {
        "request": request,
        "app": app_data,
        "neighbours": neighbours,
        "noindex": _thin,
    })


# ---------------------------------------------------------------------
# Council / town intro text (added 2026-11-24, SEO). A few plain sentences built only from numbers we already hold, so each
# council and town page reads differently. Council figures cost two small queries, so they are cached for 6 hours per council
# (about 340 entries). If a query fails or is slow the page simply renders without the text, exactly as before.
# ---------------------------------------------------------------------
_COUNCIL_INTRO_TTL = timedelta(hours=6)
_COUNCIL_INTRO_FAIL_TTL = timedelta(minutes=10)
_COUNCIL_INTRO_CACHE: dict = {}      # council_id -> (cached_at, stats dict or None)


def _plural(n: int, word: str) -> str:
    return f"{n:,} {word}{'' if n == 1 else 's'}"


async def _council_intro_stats(db, council_id: int):
    now = datetime.now(timezone.utc)
    hit = _COUNCIL_INTRO_CACHE.get(council_id)
    if hit and now - hit[0] < (_COUNCIL_INTRO_TTL if hit[1] is not None else _COUNCIL_INTRO_FAIL_TTL):
        return hit[1]
    stats = None
    try:
        row = await asyncio.wait_for(db.fetchrow("""
            SELECT COUNT(*) FILTER (WHERE submitted_date >= CURRENT_DATE - INTERVAL '30 days') AS recent,
                   COUNT(*) FILTER (WHERE decision_date >= CURRENT_DATE - INTERVAL '90 days'
                                      AND status IN ('approved', 'refused')) AS decided,
                   COUNT(*) FILTER (WHERE decision_date >= CURRENT_DATE - INTERVAL '90 days'
                                      AND status = 'approved') AS approved
            FROM planning_applications
            WHERE council_id = $1
              AND (submitted_date >= CURRENT_DATE - INTERVAL '90 days'
                   OR decision_date >= CURRENT_DATE - INTERVAL '90 days')
        """, council_id), timeout=3)
        types = await asyncio.wait_for(db.fetch("""
            SELECT work_type, COUNT(*) AS n
            FROM planning_applications
            WHERE council_id = $1
              AND submitted_date >= CURRENT_DATE - INTERVAL '30 days'
              AND work_type IS NOT NULL
              AND NOT (work_type = ANY($2::text[]))
            GROUP BY work_type
            ORDER BY n DESC
            LIMIT 3
        """, council_id, _TREND_EXCLUDE), timeout=3)
        stats = {"recent": row["recent"], "decided": row["decided"], "approved": row["approved"],
                 "types": [(WORK_TYPES.get(t["work_type"], t["work_type"]), t["n"]) for t in types]}
    except Exception:
        stats = None
    _COUNCIL_INTRO_CACHE[council_id] = (now, stats)
    return stats


def _council_intro(name: str, st) -> Optional[dict]:
    """Figures for the 'at a glance' panel; None when there is too little recent data to say anything useful."""
    if not st or st["recent"] < 3:
        return None
    types = [(lbl[0].upper() + lbl[1:], n) for lbl, n in st["types"] if lbl]
    pct = round(100 * st["approved"] / st["decided"]) if st["decided"] >= 10 else None
    return {"name": name, "recent": st["recent"], "decided": st["decided"], "pct": pct,
            "types": types if len(types) >= 2 else []}


def _town_intro(town_name: str, county: str, apps: list, radius: float, days: int) -> Optional[dict]:
    """Built from the applications already loaded for the page, so it costs no extra query."""
    n = len(apps)
    if n < 3:
        return None
    return {"name": town_name, "total": n, "days": days,
            "miles": f"{radius:g} mile{'' if radius == 1 else 's'}",
            "pending": sum(1 for a in apps if (a.get("status") or "pending") == "pending"),
            "approved": sum(1 for a in apps if a.get("status") == "approved"),
            "refused": sum(1 for a in apps if a.get("status") == "refused")}


@app.get("/council/{slug}", response_class=HTMLResponse)
async def council_page(request: Request, slug: str):
    async with get_db() as db:
        council = await db.fetchrow(
            "SELECT * FROM councils WHERE slug=$1", slug
        )
        if not council:
            raise HTTPException(404, "Council not found")

        recent = await db.fetch("""
            SELECT id, reference, address, description,
                   application_type, status, submitted_date,
                   lat, lng, geocode_quality
            FROM planning_applications
            WHERE council_id = $1
            ORDER BY submitted_date DESC NULLS LAST
            LIMIT 50
        """, council["id"])

        # ADDED (2026-09-29) — real, confirmed BNG register data for
        # this specific council. See bng_scraper.py's own module
        # docstring for the full evidence trail and honest
        # limitations (council_id is a best-effort reverse-geocode
        # match, registering_body is a legal covenant holder not a
        # seller contact, allocation planning references very often
        # predate PlanFind's own coverage of this council).
        bng_sites = await db.fetch("""
            SELECT reference, size_ha, lat, lng, registering_body, land_boundary_url
            FROM bng_gain_sites
            WHERE council_id = $1
            ORDER BY reference
        """, council["id"])
        bng_allocation_count = await db.fetchval("""
            SELECT COUNT(*) FROM bng_allocations WHERE council_id = $1
        """, council["id"])
        intro_stats = await _council_intro_stats(db, council["id"])

    apps = [dict(r) for r in recent]
    for a in apps:
        a["type_badge"] = _type_badge(a.get("application_type", ""), a.get("reference", ""))
        a["is_major"] = _is_major(a.get("application_type", ""), a.get("reference", ""))
        a["is_mapped"] = a.get("lat") is not None
        a["days_ago"] = _days_ago(a.get("submitted_date"))
        a["council_name"] = council["name"]

    _add_date_availability_flag(apps)

    map_markers = [
        {
            "id": a["id"],
            "lat": a["lat"],
            "lng": a["lng"],
            "reference": a.get("reference") or "",
            "address": a.get("address") or "",
            "is_centroid": a.get("geocode_quality") == "centroid",
        }
        for a in apps
        if a.get("lat") is not None and a.get("lng") is not None
    ]

    def _num(v):
        return float(v) if v is not None else None

    bng_sites = [dict(s) for s in bng_sites]
    bng_map_markers = [
        {
            "id": s["reference"],
            "lat": _num(s["lat"]),
            "lng": _num(s["lng"]),
            "reference": s["reference"],
            "size_ha": _num(s.get("size_ha")),
        }
        for s in bng_sites
        if s.get("lat") is not None and s.get("lng") is not None
    ]

    council_dict = dict(council)
    council_dict["date_unavailable_note"] = council["name"] in COUNCILS_WITHOUT_DATE_DATA

    fallback_date = apps[0].get("submitted_date") if apps else None
    days_since_save = _effective_days_since_save(council["last_saved_at"], fallback_date)
    council_dict["days_since_save"] = days_since_save
    council_dict["status"] = _coverage_status(council["coverage_source"], days_since_save)

    return render("council.html", {
        "request": request,
        "council": council_dict,
        "recent": apps,
        "map_markers": map_markers,
        "lat": apps[0]["lat"] if apps and apps[0].get("lat") is not None else None,
        "lng": apps[0]["lng"] if apps and apps[0].get("lat") is not None else None,
        "bng_sites": bng_sites,
        "bng_map_markers": bng_map_markers,
        "bng_allocation_count": bng_allocation_count,
        "intro": _council_intro(council["name"], intro_stats),
    })


@app.get("/about", response_class=HTMLResponse)
async def about(request: Request):
    async with get_db() as db:
        council_count, app_count = await _get_cached_homepage_stats(db)
    return render("about.html", {
        "request": request,
        "council_count": council_count,
        "app_count": app_count,
    })


@app.get("/activity", response_class=HTMLResponse)
async def activity(request: Request):
    async with get_db() as db:
        row = await db.fetchrow("""
            SELECT
                COUNT(*) FILTER (
                    WHERE submitted_date = CURRENT_DATE
                ) AS new_applications,
                COUNT(*) FILTER (
                    WHERE decision_detected_at::date = CURRENT_DATE AND status = 'approved'
                ) AS approved_today,
                COUNT(*) FILTER (
                    WHERE decision_detected_at::date = CURRENT_DATE AND status = 'refused'
                ) AS refused_today,
                COUNT(*) FILTER (
                    WHERE submitted_date = CURRENT_DATE
                    AND application_type ILIKE '%appeal%'
                ) AS appeals_today
            FROM planning_applications
        """)

        recent = await db.fetch("""
            SELECT a.id, a.reference, a.address, a.description,
                   a.application_type, a.status, a.submitted_date,
                   c.name AS council_name, c.slug AS council_slug
            FROM planning_applications a
            JOIN councils c ON c.id = a.council_id
            WHERE a.submitted_date = CURRENT_DATE
            ORDER BY a.id DESC
            LIMIT 10
        """)

    highlights = [dict(r) for r in recent]
    for h in highlights:
        h["type_badge"] = _type_badge(h.get("application_type", ""), h.get("reference", ""))
        h["status_class"] = _status_class(h.get("status", ""))

    return render("activity.html", {
        "request": request,
        "today": date.today().strftime("%A, %-d %B %Y"),
        "new_applications": row["new_applications"],
        "approved_today": row["approved_today"],
        "refused_today": row["refused_today"],
        "appeals_today": row["appeals_today"],
        "highlights": highlights,
    })

# ---------------------------------------------------------------------
# Biodiversity Net Gain (BNG) — ADDED 2026-09-29. Real, confirmed data
# from the Defra/Natural England biodiversity gain sites register (see
# bng_scraper.py's own module docstring for the full evidence trail).
#
# HONEST LIMITATIONS, deliberately surfaced here in the route logic
# too, not just in the scraper and templates:
#   - council_id on a gain site is a best-effort match via reverse-
#     geocoding its OS grid reference — confirmed accurate for ~392 of
#     ~395 sites in testing, not a guaranteed-perfect boundary match.
#   - registering_body is the legal Section 106 authority or covenant
#     holder, NOT necessarily who to contact about buying units.
#   - Allocation planning references very often predate PlanFind's own
#     coverage of that council (confirmed directly for Durham: real
#     allocation references were from 2024/2025, while PlanFind's
#     earliest Durham record is July 2026) — matched_application_id
#     being null on the overwhelming majority of allocations is
#     expected, not a bug.
#   - The register itself has no prices, availability, or landowner
#     contact information. This can only ever point someone toward the
#     real register for further research.
# ---------------------------------------------------------------------

@app.get("/biodiversity-gain-sites", response_class=HTMLResponse)
async def bng_sites_index(request: Request):
    async with get_db() as db:
        sites = await db.fetch("""
            SELECT b.reference, b.size_ha, b.lat, b.lng, b.registering_body,
                   b.baseline_area_ha, b.planned_area_ha, b.land_boundary_url,
                   c.name AS council_name, c.slug AS council_slug
            FROM bng_gain_sites b
            LEFT JOIN councils c ON c.id = b.council_id
            WHERE b.lat IS NOT NULL AND b.lng IS NOT NULL
            ORDER BY b.reference
        """)
        total_sites = await db.fetchval("SELECT COUNT(*) FROM bng_gain_sites")
        total_allocations = await db.fetchval("SELECT COUNT(*) FROM bng_allocations")
        last_scraped = await db.fetchval("SELECT MAX(last_scraped_at) FROM bng_gain_sites")

    sites = [dict(s) for s in sites]

    # REAL FIX — Postgres NUMERIC columns return Python Decimal
    # objects, which json.dumps (used by Jinja2's |tojson filter)
    # cannot serialize. This crashed the whole page in production.
    # Converting every numeric value to a plain float, not just
    # size_ha, since lat/lng could hit the same issue.
    def _num(v):
        return float(v) if v is not None else None

    map_markers = [
        {
            "id": s["reference"],
            "lat": _num(s["lat"]),
            "lng": _num(s["lng"]),
            "reference": s["reference"],
            "size_ha": _num(s.get("size_ha")),
            "council_name": s.get("council_name") or "Council not confirmed",
            "registering_body": s.get("registering_body") or "",
        }
        for s in sites
    ]

    return render("bng_sites.html", {
        "request": request,
        "sites": sites,
        "map_markers": map_markers,
        "total_sites": total_sites,
        "sites_with_coordinates": len(sites),
        "total_allocations": total_allocations,
        "last_scraped": last_scraped,
    })

_TRENDS_CACHE: dict = {"ctx": None, "at": None}
_TRENDS_CACHE_TTL = timedelta(hours=1)

# Work types that are real building work (admin, trees, adverts, blank and "other" are left out of the trends).
_TREND_EXCLUDE = ["admin", "unknown", "other", "trees", "signage"]
_TREND_NICHE_TAGS = ["large_site", "farm_diversification", "commercial_conversion"]
_TREND_LEADER_TYPES = ["new_dwelling", "loft_conversion", "rear_extension", "solar"]


@app.get("/trends", response_class=HTMLResponse)
async def trends(request: Request):
    now = datetime.now(timezone.utc)
    if (_TRENDS_CACHE["ctx"] is not None and _TRENDS_CACHE["at"] is not None
            and now - _TRENDS_CACHE["at"] < _TRENDS_CACHE_TTL):
        return render("trends.html", {"request": request, **_TRENDS_CACHE["ctx"]})

    async with get_db() as db:
        # 1) Most active councils (collected applications, last 30 days)
        most_active_rows = await db.fetch("""
            SELECT c.name, c.slug, COUNT(*) AS recent_count
            FROM planning_applications pa
            JOIN councils c ON c.id = pa.council_id
            WHERE pa.submitted_date >= CURRENT_DATE - INTERVAL '30 days'
            GROUP BY c.id, c.name, c.slug
            ORDER BY recent_count DESC
            LIMIT 10
        """)

        # 2) National mix of real building work, last 90 days
        mix_rows = await db.fetch("""
            SELECT work_type, COUNT(*) AS n
            FROM planning_applications
            WHERE submitted_date >= CURRENT_DATE - INTERVAL '90 days'
              AND work_type IS NOT NULL
              AND NOT (work_type = ANY($1::text[]))
            GROUP BY work_type
            ORDER BY n DESC
        """, _TREND_EXCLUDE)
        mix_total = sum(r["n"] for r in mix_rows)
        work_mix = [
            {"key": r["work_type"], "label": WORK_TYPES.get(r["work_type"], r["work_type"]),
             "count": r["n"], "pct": round(100 * r["n"] / mix_total, 1) if mix_total else 0}
            for r in mix_rows
        ]

        # 3) Where each type of work is most common (share of a council's own applications)
        lead_rows = await db.fetch("""
            SELECT c.name, c.slug,
                   COUNT(*) AS total_count,
                   COUNT(*) FILTER (WHERE pa.work_type = 'new_dwelling')   AS new_dwelling,
                   COUNT(*) FILTER (WHERE pa.work_type = 'loft_conversion') AS loft_conversion,
                   COUNT(*) FILTER (WHERE pa.work_type = 'rear_extension') AS rear_extension,
                   COUNT(*) FILTER (WHERE pa.work_type = 'solar')          AS solar
            FROM planning_applications pa
            JOIN councils c ON c.id = pa.council_id
            WHERE pa.submitted_date >= CURRENT_DATE - INTERVAL '90 days'
              AND pa.work_type IS NOT NULL
              AND pa.work_type <> 'unknown'
            GROUP BY c.id, c.name, c.slug
            HAVING COUNT(*) >= 50
        """)
        type_leaders = {}
        for key in _TREND_LEADER_TYPES:
            ranked = [
                {"name": r["name"], "slug": r["slug"], "count": r[key], "total": r["total_count"],
                 "pct": round(100.0 * r[key] / r["total_count"], 1)}
                for r in lead_rows if r[key] >= 5
            ]
            ranked.sort(key=lambda x: x["pct"], reverse=True)
            type_leaders[key] = ranked[:5]

        # 4) Decision speed: median days from submission to decision, last 12 months
        speed_rows = await db.fetch("""
            SELECT c.name, c.slug, COUNT(*) AS n,
                   percentile_cont(0.5) WITHIN GROUP (ORDER BY (pa.decision_date::date - pa.submitted_date::date)) AS median_days
            FROM planning_applications pa
            JOIN councils c ON c.id = pa.council_id
            WHERE pa.status IN ('approved', 'refused')
              AND pa.decision_date IS NOT NULL AND pa.submitted_date IS NOT NULL
              AND pa.decision_date >= CURRENT_DATE - INTERVAL '365 days'
              AND pa.decision_date >= pa.submitted_date
              AND (pa.decision_date::date - pa.submitted_date::date) <= 730
            GROUP BY c.id, c.name, c.slug
            HAVING COUNT(*) >= 30
               AND percentile_cont(0.5) WITHIN GROUP (ORDER BY (pa.decision_date::date - pa.submitted_date::date)) >= 3
        """)
        speed_list = [{"name": r["name"], "slug": r["slug"], "n": r["n"], "median": round(float(r["median_days"]))}
                      for r in speed_rows]
        speed_list.sort(key=lambda x: x["median"])
        speed_fast = speed_list[:8]
        speed_slow = list(reversed(speed_list[-8:])) if len(speed_list) > 8 else []

        # 5) Approval rate by type of work, decisions in the last 12 months
        appr_type_rows = await db.fetch("""
            SELECT work_type,
                   COUNT(*) AS decided,
                   COUNT(*) FILTER (WHERE status = 'approved') AS approved
            FROM planning_applications
            WHERE status IN ('approved', 'refused')
              AND COALESCE(decision_date, submitted_date) >= CURRENT_DATE - INTERVAL '365 days'
              AND work_type IS NOT NULL
              AND NOT (work_type = ANY($1::text[]))
            GROUP BY work_type
            HAVING COUNT(*) >= 200
            ORDER BY 100.0 * COUNT(*) FILTER (WHERE status = 'approved') / COUNT(*) DESC
        """, _TREND_EXCLUDE)
        approval_by_type = [
            {"label": WORK_TYPES.get(r["work_type"], r["work_type"]), "decided": r["decided"],
             "pct": round(100.0 * r["approved"] / r["decided"], 1)}
            for r in appr_type_rows
        ]

        # 6) Approval rate by council (kept, now last 12 months and a higher minimum)
        approval_rows = await db.fetch("""
            SELECT c.name, c.slug,
                   COUNT(*) AS decided_count,
                   ROUND(100.0 * COUNT(*) FILTER (WHERE pa.status = 'approved') / COUNT(*), 1) AS approval_rate_pct
            FROM councils c
            JOIN planning_applications pa ON pa.council_id = c.id
            WHERE pa.status IN ('approved', 'refused')
              AND COALESCE(pa.decision_date, pa.submitted_date) >= CURRENT_DATE - INTERVAL '365 days'
            GROUP BY c.id, c.name, c.slug
            HAVING COUNT(*) >= 50
               AND COUNT(*) FILTER (WHERE pa.status = 'refused') * 100.0 / COUNT(*) >= 3
            ORDER BY approval_rate_pct DESC
        """)

        # 7) Specialist niches (tagged applications, last 12 months): councils with the most
        niche_leaders = {}
        for tag in _TREND_NICHE_TAGS:
            rows = await db.fetch("""
                SELECT c.name, c.slug, COUNT(*) AS n
                FROM planning_applications pa
                JOIN councils c ON c.id = pa.council_id
                WHERE pa.tags @> ARRAY[$1]::text[]
                  AND pa.submitted_date >= CURRENT_DATE - INTERVAL '365 days'
                GROUP BY c.id, c.name, c.slug
                ORDER BY n DESC
                LIMIT 5
            """, tag)
            niche_leaders[tag] = [dict(r) for r in rows]

    approval_all = [dict(r) for r in approval_rows]
    approval_top = approval_all[:15]
    approval_bottom = approval_all[-15:] if len(approval_all) > 30 else []
    if len(approval_all) <= 30:
        approval_top = approval_all

    ctx = {
        "most_active": [dict(r) for r in most_active_rows],
        "work_mix": work_mix,
        "type_leaders": type_leaders,
        "leader_labels": {k: WORK_TYPES[k] for k in _TREND_LEADER_TYPES},
        "speed_fast": speed_fast,
        "speed_slow": speed_slow,
        "approval_by_type": approval_by_type,
        "approval_top": approval_top,
        "approval_bottom": approval_bottom,
        "approval_total": len(approval_all),
        "niche_leaders": niche_leaders,
        "niche_labels": {t: TAG_META[t]["title"] for t in _TREND_NICHE_TAGS},
        "niche_links": {"large_site": "/large-sites", "farm_diversification": "/farm-diversification",
                        "commercial_conversion": "/commercial-conversion"},
    }
    _TRENDS_CACHE["ctx"] = ctx
    _TRENDS_CACHE["at"] = now
    return render("trends.html", {"request": request, **ctx})


async def _render_tag_page(request: Request, tag: str, status: Optional[str],
                            council: Optional[str], keyword: Optional[str] = None,
                            sort: Optional[str] = None,
                            date_from: Optional[str] = None,
                            date_to: Optional[str] = None) -> HTMLResponse:
    status = status or None
    council = council or None
    date_from_parsed = _parse_date_param(date_from)
    date_to_parsed = _parse_date_param(date_to)

    meta = TAG_META[tag]
    async with get_db() as db:
        applications = await _fetch_tagged_applications(
            db, tag, status=status, council_slug=council,
            keyword=keyword, sort=sort,
            date_from=date_from_parsed, date_to=date_to_parsed,
        )
        council_options = await _fetch_tag_council_options(db, tag)

    return render("tag_search.html", {
        "request": request,
        "tag": tag,
        "title": meta["title"],
        "intro": meta["intro"],
        "applications": applications,
        "total": len(applications),
        "status": status,
        "council": council,
        "keyword": keyword or "",
        "sort": sort or DEFAULT_SORT,
        "date_from": date_from_parsed.isoformat() if date_from_parsed else "",
        "date_to": date_to_parsed.isoformat() if date_to_parsed else "",
        "council_options": council_options,
    })


@app.get("/large-sites", response_class=HTMLResponse)
async def large_sites(request: Request, status: Optional[str] = None, council: Optional[str] = None,
                       keyword: Optional[str] = None, sort: Optional[str] = None,
                       date_from: Optional[str] = None, date_to: Optional[str] = None):
    return await _render_tag_page(request, "large_site", status, council, keyword, sort, date_from, date_to)


@app.get("/farm-diversification", response_class=HTMLResponse)
async def farm_diversification(request: Request, status: Optional[str] = None, council: Optional[str] = None,
                                keyword: Optional[str] = None, sort: Optional[str] = None,
                                date_from: Optional[str] = None, date_to: Optional[str] = None):
    return await _render_tag_page(request, "farm_diversification", status, council, keyword, sort, date_from, date_to)


@app.get("/commercial-conversion", response_class=HTMLResponse)
async def commercial_conversion(request: Request, status: Optional[str] = None, council: Optional[str] = None,
                                 keyword: Optional[str] = None, sort: Optional[str] = None,
                                 date_from: Optional[str] = None, date_to: Optional[str] = None):
    return await _render_tag_page(request, "commercial_conversion", status, council, keyword, sort, date_from, date_to)


_COUNCILS_WITH_COUNTS_CACHE: dict = {"rows": None, "cached_at": None}
_COUNCILS_WITH_COUNTS_CACHE_TTL = timedelta(minutes=15)


async def _get_cached_councils_with_counts(db) -> list[dict]:
    now = datetime.now(timezone.utc)
    cached_at = _COUNCILS_WITH_COUNTS_CACHE["cached_at"]
    if (_COUNCILS_WITH_COUNTS_CACHE["rows"] is not None
            and cached_at is not None
            and now - cached_at < _COUNCILS_WITH_COUNTS_CACHE_TTL):
        return _COUNCILS_WITH_COUNTS_CACHE["rows"]

    rows = await db.fetch("""
        SELECT c.name, c.slug, c.region, c.system, c.coverage_source, c.portal_url,
               c.last_saved_at,
               COUNT(pa.id) AS app_count,
               MAX(pa.submitted_date) AS latest_date
        FROM councils c
        LEFT JOIN planning_applications pa ON pa.council_id = c.id
        WHERE c.active = TRUE
        GROUP BY c.id, c.name, c.slug, c.region, c.system, c.coverage_source,
                 c.portal_url, c.last_saved_at
        ORDER BY c.name
    """)
    result = [dict(r) for r in rows]
    _COUNCILS_WITH_COUNTS_CACHE["rows"] = result
    _COUNCILS_WITH_COUNTS_CACHE["cached_at"] = now
    return result


@app.get("/councils", response_class=HTMLResponse)
async def councils_list(request: Request):
    async with get_db() as db:
        councils = await _get_cached_councils_with_counts(db)

    councils = [dict(c) for c in councils]
    for c in councils:
        c["date_unavailable_note"] = c["name"] in COUNCILS_WITHOUT_DATE_DATA

    covered = [
        c for c in councils
        if c["coverage_source"] not in ("pending", "none", "manual_link")
        and c["app_count"] > 0
    ]
    for c in covered:
        c["area_aliases"] = COUNCIL_AREA_ALIASES.get(c["name"], [])
        c["search_haystack"] = " ".join([c["name"]] + c["area_aliases"]).lower()
        days_since_save = _effective_days_since_save(c["last_saved_at"], c["latest_date"])
        c["days_since_save"] = days_since_save
        c["status"] = _coverage_status(c["coverage_source"], days_since_save)

    manual_link = [
        c for c in councils
        if c not in covered
        and c["coverage_source"] == "manual_link"
        and c["portal_url"]
    ]

    pending = [c for c in councils if c not in covered and c not in manual_link]

    return render("councils.html", {
        "request": request,
        "covered": covered,
        "manual_link": manual_link,
        "pending": pending,
        "total": len(councils),
        "covered_count": len(covered),
    })


@app.get("/api/coverage-map-data")
async def coverage_map_data():
    async with get_db() as db:
        councils = await _get_cached_councils_with_counts(db)

    # Map boundary shapes use the official ONS spelling; a few council
    # names in our DB differ. Send both so the map can match either.
    MAP_NAME_ALIASES = {
        "Comhairle nan Eilean Siar": "Na h-Eileanan Siar",
    }

    result = []
    for c in councils:
        if c["coverage_source"] in ("pending", "none", "manual_link") or c["app_count"] == 0:
            continue
        days_since_save = _effective_days_since_save(c["last_saved_at"], c["latest_date"])
        status = _coverage_status(c["coverage_source"], days_since_save)
        entry = {
            "name": c["name"],
            "status": status["key"],
            "app_count": c["app_count"],
        }
        result.append(entry)
        alias = MAP_NAME_ALIASES.get(c["name"])
        if alias:
            result.append({**entry, "name": alias})

    return JSONResponse(result)

# ---------------------------------------------------------------------
# Sitemap & robots.txt — ADDED 2026-09-17. Real, dynamically-built
# sitemap covering every real, live page on the site (not a hand-
# maintained static file, which would immediately go stale as
# councils/towns/guides are added). Reuses the SAME cached council
# query already used by /councils and /api/coverage-map-data
# (_get_cached_councils_with_counts) rather than a fresh duplicate
# query, matching this file's existing caching discipline.
# ---------------------------------------------------------------------

SITE_BASE_URL = "https://www.planfind.co.uk"  # www = the host Search Console and Google already use (changed 2026-11-23 from non-www)


# 2026-11-23: the sitemap is now an INDEX: /sitemap-pages.xml (static pages, councils, towns, guides - what /sitemap.xml used to
# be) plus /sitemap-applications-N.xml listing the most recently submitted/decided applications. Individual application pages
# are what people actually search for (address searches, ~14% click-through in Search Console) but were never in the sitemap.
# Kept deliberately small (newest SITEMAP_APP_MAX applications from the last SITEMAP_APP_DAYS days) so Googlebot's crawling
# stays gentle on the Render bandwidth/CPU; raise the numbers later once crawling is seen to be fine.
SITEMAP_APP_DAYS = 30
SITEMAP_APP_MAX = 10000
SITEMAP_APP_PER_FILE = 5000
_sitemap_app_cache = {"at": 0.0, "ids": []}


async def _sitemap_application_ids(db) -> list:
    import time as _t
    if _sitemap_app_cache["ids"] and _t.time() - _sitemap_app_cache["at"] < 6 * 3600:
        return _sitemap_app_cache["ids"]
    rows = await db.fetch("""
        SELECT a.id
        FROM planning_applications a
        WHERE a.address IS NOT NULL AND a.address <> ''
          AND (a.submitted_date::date >= CURRENT_DATE - $1::int
               OR a.decision_date::date >= CURRENT_DATE - $1::int)
        ORDER BY GREATEST(COALESCE(a.submitted_date::date, DATE '1900-01-01'),
                          COALESCE(a.decision_date::date,  DATE '1900-01-01')) DESC, a.id DESC
        LIMIT $2
    """, SITEMAP_APP_DAYS, SITEMAP_APP_MAX)
    ids = [r["id"] for r in rows]
    _sitemap_app_cache["ids"] = ids
    _sitemap_app_cache["at"] = _t.time()
    return ids


@app.get("/sitemap.xml")
async def sitemap():
    async with get_db() as db:
        ids = await _sitemap_application_ids(db)
    n_files = (len(ids) + SITEMAP_APP_PER_FILE - 1) // SITEMAP_APP_PER_FILE
    parts = ['<?xml version="1.0" encoding="UTF-8"?>',
             '<sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">',
             f"<sitemap><loc>{SITE_BASE_URL}/sitemap-pages.xml</loc></sitemap>"]
    for i in range(1, n_files + 1):
        parts.append(f"<sitemap><loc>{SITE_BASE_URL}/sitemap-applications-{i}.xml</loc></sitemap>")
    parts.append("</sitemapindex>")
    return PlainTextResponse(content="\n".join(parts), media_type="application/xml")


@app.get("/sitemap-applications-{n}.xml")
async def sitemap_applications(n: int):
    async with get_db() as db:
        ids = await _sitemap_application_ids(db)
    chunk = ids[(n - 1) * SITEMAP_APP_PER_FILE: n * SITEMAP_APP_PER_FILE] if n >= 1 else []
    if not chunk:
        raise HTTPException(404, "No such sitemap")
    parts = ['<?xml version="1.0" encoding="UTF-8"?>',
             '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">']
    parts += [f"<url><loc>{SITE_BASE_URL}/application/{i}</loc></url>" for i in chunk]
    parts.append("</urlset>")
    return PlainTextResponse(content="\n".join(parts), media_type="application/xml")


_sitemap_town_cache = {"at": 0.0, "rows": []}


async def _sitemap_active_towns(db) -> list:
    """2026-12-06 (SEO): only towns in a ~3.5 mile grid cell holding at least TOWN_SITEMAP_MIN_CELL applications from the
    last 30 days. One grouped query over the lat/lng index, cached for 6 hours. On failure returns the last good list."""
    import time as _t
    if _sitemap_town_cache["rows"] and _t.time() - _sitemap_town_cache["at"] < 6 * 3600:
        return _sitemap_town_cache["rows"]
    try:
        rows = await asyncio.wait_for(db.fetch("""
            WITH c AS (
                SELECT floor(lat / 0.05) AS la, floor(lng / 0.08) AS lo, COUNT(*) AS n
                FROM planning_applications
                WHERE lat IS NOT NULL AND lng IS NOT NULL
                  AND submitted_date >= CURRENT_DATE - INTERVAL '30 days'
                GROUP BY 1, 2
                HAVING COUNT(*) >= $1
            )
            SELECT t.slug
            FROM towns t
            JOIN c ON c.la = floor(t.lat / 0.05) AND c.lo = floor(t.lng / 0.08)
        """, TOWN_SITEMAP_MIN_CELL), timeout=20)
    except Exception:
        return _sitemap_town_cache["rows"]
    _sitemap_town_cache["rows"] = rows
    _sitemap_town_cache["at"] = _t.time()
    return rows


@app.get("/sitemap-pages.xml")
async def sitemap_pages():
    async with get_db() as db:
        councils = await _get_cached_councils_with_counts(db)
        towns = await _sitemap_active_towns(db)
        guides = await db.fetch("SELECT slug FROM guides")

    # Only real, genuinely covered councils - matching the same
    # covered/pending split already used by /councils, so a council
    # with no real data yet doesn't get indexed as an empty page.
    covered_slugs = [
        c["slug"] for c in councils
        if c["coverage_source"] not in ("pending", "none", "manual_link")
        and c["app_count"] > 0
    ]

    static_urls = [
        "/", "/councils", "/trends", "/guides", "/towns", "/about", "/pricing",
        "/coverage-gaps", "/find-a-professional", "/large-sites",
        "/farm-diversification", "/commercial-conversion",
        "/postcode-search", "/bulk-search", "/street-history", "/activity",
    ]

    urls = list(static_urls)
    urls += [f"/council/{slug}" for slug in covered_slugs]
    urls += [f"/towns/{t['slug']}" for t in towns]
    urls += [f"/guides/{g['slug']}" for g in guides]

    xml_parts = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">',
    ]
    for path in urls:
        xml_parts.append(f"<url><loc>{SITE_BASE_URL}{path}</loc></url>")
    xml_parts.append("</urlset>")

    return PlainTextResponse(content="\n".join(xml_parts), media_type="application/xml")


@app.get("/robots.txt")
async def robots():
    # Points crawlers directly at the sitemap — the standard,
    # automatic discovery method alongside manually submitting it in
    # Search Console.
    # 2026-10-17: SEO/junk crawlers blocked by name (also refused with a
    # 403 in _bandwidth_policy above, since some ignore robots.txt), and
    # query-driven pages that have no search value but cost a database
    # query per hit (/search, street history) are closed to everyone, as
    # are the deep "&page=N" pages of the professionals directory.
    # Search Console (2026-10-17) showed the filtered town pages
    # (?town=...) are starting to get impressions for local trade
    # searches, so those stay crawlable.
    blocked = ["AhrefsBot", "SemrushBot", "Bytespider", "PetalBot", "MJ12bot", "DotBot",
               "meta-externalagent", "Amazonbot", "CCBot"]
    parts = [f"User-agent: {b}\nDisallow: /\n" for b in blocked]
    rules = (
        "Allow: /\n"
        "Disallow: /search\n"
        "Disallow: /bulk-search\n"
        "Disallow: /street-history?\n"
        "Disallow: /find-a-professional?*page=\n"
        "Disallow: /admin/\n"
        "Disallow: /api/\n"
        "Disallow: /confirm/\n"
        "Disallow: /unsubscribe/\n"
    )
    # 2026-12-19: Bing was ~44% of all requests (about 2 a second on /application/ pages). Crawl-delay asks it to slow down a
    # touch. A named group replaces the "*" group for that bot, so the same rules are repeated for it.
    parts.append("User-agent: bingbot\nCrawl-delay: 2\n" + rules)
    parts.append("User-agent: *\n" + rules + f"Sitemap: {SITE_BASE_URL}/sitemap.xml\n")
    content = "\n".join(parts)
    return PlainTextResponse(content=content, media_type="text/plain")

KNOWN_GAP_REASONS = {
    "Solihull Metropolitan Borough Council":
        "The council's server is refusing connections from our automated "
        "systems specifically (confirmed consistent, not a general outage).",
    "Bolsover District Council":
        "The council's website is blocking automated access with a security "
        "check (confirmed via a real form-submission test).",
    "North East Derbyshire District Council":
        "The council's website is blocking automated access with a security "
        "check (confirmed via a real form-submission test).",
    "Brighton and Hove City Council":
        "The council's planning search consistently returns a blank page to "
        "our automated systems (confirmed via repeated, independent tests).",
}

GAP_THRESHOLD_DAYS = 10

DELAYED_THRESHOLD_DAYS = 3


def _effective_days_since_save(last_saved_at, fallback_date: Optional[date]) -> Optional[int]:
    if last_saved_at is not None:
        return (date.today() - last_saved_at.date()).days
    if fallback_date is not None:
        return (date.today() - fallback_date).days
    return None


def _coverage_status(coverage_source: str, days_since_save: Optional[int]) -> dict:
    if coverage_source in ("pending", "none", "manual_link"):
        return {"key": "offline", "emoji": "🔴", "label": "Not yet covered"}
    if days_since_save is None:
        return {"key": "offline", "emoji": "🔴", "label": "Offline"}
    if days_since_save >= GAP_THRESHOLD_DAYS:
        return {"key": "offline", "emoji": "🔴", "label": "Offline"}
    if days_since_save >= DELAYED_THRESHOLD_DAYS:
        return {"key": "delayed", "emoji": "🟠", "label": "Delayed"}
    return {"key": "live", "emoji": "🟢", "label": "Live"}


COUNCIL_AREA_ALIASES = {
    "North Yorkshire Council": [
        "Harrogate", "Scarborough", "Craven", "Hambleton", "Selby",
    ],
}



@app.get("/coverage-gaps", response_class=HTMLResponse)
async def coverage_gaps(request: Request):
    async with get_db() as db:
        rows = await db.fetch("""
            SELECT name, slug, system, coverage_source, portal_url,
                   last_saved_at,
                   (CURRENT_DATE - last_saved_at::date) AS days_since_save
            FROM councils
            WHERE active = true
            AND coverage_source NOT IN ('pending', 'none', 'manual_link')
            AND last_saved_at IS NOT NULL
            AND last_saved_at < NOW() - (INTERVAL '1 day' * $1)
            ORDER BY last_saved_at ASC
        """, GAP_THRESHOLD_DAYS)

    gaps = [dict(r) for r in rows]
    for g in gaps:
        g["known_reason"] = KNOWN_GAP_REASONS.get(g["name"])

    return render("coverage_gaps.html", {
        "request": request,
        "gaps": gaps,
        "total": len(gaps),
        "threshold_days": GAP_THRESHOLD_DAYS,
    })


TOWN_RADIUS_MILES = 3.0
TOWN_DAYS_BACK = 30
TOWN_MIN_APPS_INDEX = 5       # 2026-12-06 (SEO): a town page needs at least this many recent applications to be indexed
TOWN_SITEMAP_MIN_CELL = 12    # sitemap uses a cheap grid count, set higher than the page rule so listed towns pass it


@app.get("/towns", response_class=HTMLResponse)
async def towns_index(request: Request, q: Optional[str] = None):
    q_clean = (q or "").strip()

    async with get_db() as db:
        if q_clean and len(q_clean) >= 2:
            rows = await db.fetch("""
                SELECT name, slug, county, region
                FROM towns
                WHERE name ILIKE '%' || $1 || '%'
                ORDER BY similarity(name, $1) DESC, name
                LIMIT 50
            """, q_clean)
        else:
            rows = await db.fetch("""
                SELECT name, slug, county, region
                FROM towns
                ORDER BY name
                LIMIT 100
            """)

        total_towns = await db.fetchval("SELECT COUNT(*) FROM towns")
        counties = await db.fetch("""
            SELECT DISTINCT county FROM towns
            WHERE county IS NOT NULL AND county != ''
            ORDER BY county
        """)

    return render("towns.html", {
        "request": request,
        "q": q_clean,
        "towns": [dict(r) for r in rows],
        "total_towns": total_towns,
        "counties": [c["county"] for c in counties],
        "searched": bool(q_clean),
    })


@app.get("/towns/county/{county_slug}", response_class=HTMLResponse)
async def towns_by_county(request: Request, county_slug: str):
    # The link in towns.html is county|lower|replace(' ', '-'), so match on exactly that
    # (counties such as "Southend-on-Sea" or "Powys - Powys" contain hyphens, which the old
    # slug.replace("-", " ") lookup could never match, giving 404s).
    async with get_db() as db:
        rows = await db.fetch("""
            SELECT name, slug, county, region
            FROM towns
            WHERE lower(replace(county, ' ', '-')) = $1
            ORDER BY name
        """, county_slug.lower())

    if not rows:
        raise HTTPException(404, "County not found")

    return render("towns.html", {
        "request": request,
        "q": "",
        "towns": [dict(r) for r in rows],
        "total_towns": len(rows),
        "counties": [],
        "searched": False,
        "county_filter": rows[0]["county"],
    })


@app.get("/towns/{slug}", response_class=HTMLResponse)
async def town_page(request: Request, slug: str, radius: float = TOWN_RADIUS_MILES,
                     days: int = TOWN_DAYS_BACK, status: Optional[str] = None,
                     app_type: Optional[str] = None, keyword: Optional[str] = None,
                     sort: Optional[str] = None, date_from: Optional[str] = None,
                     date_to: Optional[str] = None):
    date_from_parsed = _parse_date_param(date_from)
    date_to_parsed = _parse_date_param(date_to)

    async with get_db() as db:
        town = await db.fetchrow("SELECT * FROM towns WHERE slug = $1", slug)
        if not town:
            raise HTTPException(404, "Town not found")

        applications = await _fetch_applications(
            db, town["lat"], town["lng"], radius, days, status, app_type,
            keyword, sort, date_from_parsed, date_to_parsed,
        )

        council = None
        if town["county"]:
            council = await db.fetchrow("""
                SELECT id, name, slug, coverage_source, portal_url, system
                FROM councils
                WHERE name ILIKE $1
                LIMIT 1
            """, f"%{town['county']}%")

    map_markers = [
        {
            "id": a["id"],
            "lat": a["lat"],
            "lng": a["lng"],
            "reference": a.get("reference") or "",
            "address": a.get("address") or "",
            "is_centroid": a.get("geocode_quality") == "centroid",
        }
        for a in applications
        if a.get("lat") is not None and a.get("lng") is not None
    ]

    coverage = _coverage_message(council, town["county"] or "") if council else None

    return render("town.html", {
        "request": request,
        "town": dict(town),
        "radius": radius,
        "days": days,
        "status": status,
        "app_type": app_type,
        "keyword": keyword or "",
        "sort": sort or DEFAULT_SORT,
        "sort_options": SORT_OPTIONS,
        "date_from": date_from_parsed.isoformat() if date_from_parsed else "",
        "date_to": date_to_parsed.isoformat() if date_to_parsed else "",
        "status_options": STATUS_FILTER_OPTIONS,
        "type_options": TYPE_FILTER_OPTIONS,
        "applications": applications,
        "map_markers": map_markers,
        "total": len(applications),
        "lat": town["lat"],
        "lng": town["lng"],
        "council": dict(council) if council else None,
        "coverage": coverage,
        "intro": (None if (keyword or status or app_type or date_from_parsed or date_to_parsed)
                  else _town_intro(town["name"], town["county"] or "", applications, radius, days)),
        # 2026-12-06 (SEO): filtered views and places with few recent applications are near-duplicates of their neighbours
        "noindex": bool(keyword or status or app_type or date_from_parsed or date_to_parsed
                        or radius != TOWN_RADIUS_MILES or days != TOWN_DAYS_BACK
                        or len(applications) < TOWN_MIN_APPS_INDEX),
    })


GUIDE_CATEGORY_META = {
    "getting_started": {
        "title": "Getting Started",
        "description": "The basics of applying for planning permission and how the process works.",
    },
    "farm_diversification": {
        "title": "Farm Diversification",
        "description": "Converting agricultural buildings under permitted development.",
    },
    "commercial_conversion": {
        "title": "Commercial Conversion",
        "description": "Converting commercial buildings to residential use.",
    },
    "large_sites": {
        "title": "Large Sites",
        "description": "Major applications, large developments, and how they differ.",
    },
    "home_improvements": {
        "title": "Homes and Extensions",
        "description": "Extensions, lofts, heritage rules and trees: what you can do and what needs consent.",
    },
    "commenting_objecting": {
        "title": "Commenting and Objecting",
        "description": "How to have your say on an application, what counts, and what happens when rules are broken.",
    },
    "decisions_appeals": {
        "title": "Decisions and Appeals",
        "description": "Conditions, refusals, appeals and certificates of lawfulness.",
    },
    "planning_terms": {
        "title": "Planning Terms Explained",
        "description": "Application types, use classes, developer contributions and biodiversity net gain in plain English.",
    },
    "uk_nations": {
        "title": "Planning Across the UK",
        "description": "How planning works in Wales, Scotland and Northern Ireland, and where it differs from England.",
    },
}

GUIDE_CATEGORY_TAG = {
    "farm_diversification": "farm_diversification",
    "commercial_conversion": "commercial_conversion",
    "large_sites": "large_site",
}
GUIDE_CATEGORY_SEARCH_URL = {
    "farm_diversification": "/farm-diversification",
    "commercial_conversion": "/commercial-conversion",
    "large_sites": "/large-sites",
}

GUIDE_CATEGORY_NATIONAL_STAT = {
    "farm_diversification": {
        "number": "395",
        "label": "new homes from agricultural building conversions in England",
        "period": "2025–26",
        "source": "MHCLG, Housing Supply: Net Additional Dwellings (published 26 Nov 2026)",
    },
    "commercial_conversion": {
        "number": "5,628",
        "label": "new homes from office and commercial building conversions in England",
        "period": "2025–26",
        "source": "MHCLG, Housing Supply: Net Additional Dwellings (published 26 Nov 2026)",
    },
    "large_sites": {
        "number": "246,000",
        "label": "housing units applied for via outline applications in England",
        "period": "year to Jun 2026",
        "source": "MHCLG Planning Applications Statistics",
    },
}


@app.get("/guides", response_class=HTMLResponse)
async def guides_index(request: Request):
    async with get_db() as db:
        rows = await db.fetch("""
            SELECT slug, category, title, summary, reading_minutes
            FROM guides
            ORDER BY category, title
        """)

        category_counts: dict[str, int] = {}
        for cat_key, tag in GUIDE_CATEGORY_TAG.items():
            count = await db.fetchval(
                "SELECT COUNT(*) FROM planning_applications WHERE tags @> ARRAY[$1]::text[]",
                tag,
            )
            category_counts[cat_key] = count

    guides_by_category: dict[str, list[dict]] = {}
    for r in rows:
        guides_by_category.setdefault(r["category"], []).append(dict(r))

    return render("guides.html", {
        "request": request,
        "guides_by_category": guides_by_category,
        "category_meta": GUIDE_CATEGORY_META,
        "category_counts": category_counts,
        "category_search_url": GUIDE_CATEGORY_SEARCH_URL,
        "category_national_stat": GUIDE_CATEGORY_NATIONAL_STAT,
    })


@app.get("/guides/{slug}", response_class=HTMLResponse)
async def guide_detail(request: Request, slug: str):
    async with get_db() as db:
        guide = await db.fetchrow("SELECT * FROM guides WHERE slug = $1", slug)
        if not guide:
            raise HTTPException(404, "Guide not found")

        related = await db.fetch("""
            SELECT slug, title, summary
            FROM guides
            WHERE category = $1 AND slug != $2
            ORDER BY title
            LIMIT 3
        """, guide["category"], slug)

    body_html = _markdown_lib.markdown(guide["body_markdown"])

    return render("guide.html", {
        "request": request,
        "guide": dict(guide),
        "body_html": body_html,
        "category_meta": GUIDE_CATEGORY_META.get(guide["category"], {}),
        "related": [dict(r) for r in related],
    })


PROFESSIONAL_TRADE_LABELS = {
    "architect":        "Architects",
    "general_builder":  "General Builders",
    "electrician":      "Electricians",
    "plumber_heating":  "Plumbers & Heating Engineers",
    "roofer":           "Roofers",
    "plasterer":        "Plasterers",
    "joiner_carpenter": "Joiners & Carpenters",
    "glazier":          "Glaziers",
}

_PROFESSIONALS_STATIC_CACHE: dict = {"names": None, "last_synced": None, "cached_at": None}
_PROFESSIONALS_STATIC_CACHE_TTL = timedelta(hours=6)


async def _get_cached_professionals_static_data(db) -> tuple[list[str], object]:
    now = datetime.now(timezone.utc)
    cached_at = _PROFESSIONALS_STATIC_CACHE["cached_at"]
    if (_PROFESSIONALS_STATIC_CACHE["names"] is not None
            and cached_at is not None
            and now - cached_at < _PROFESSIONALS_STATIC_CACHE_TTL):
        return _PROFESSIONALS_STATIC_CACHE["names"], _PROFESSIONALS_STATIC_CACHE["last_synced"]

    rows = await db.fetch("""
        SELECT DISTINCT t.name
        FROM professionals p
        JOIN towns t ON t.id = p.town_id
        ORDER BY t.name
    """)
    names = [r["name"] for r in rows]
    last_synced = await db.fetchval("SELECT MAX(last_synced_at) FROM professionals")

    _PROFESSIONALS_STATIC_CACHE["names"] = names
    _PROFESSIONALS_STATIC_CACHE["last_synced"] = last_synced
    _PROFESSIONALS_STATIC_CACHE["cached_at"] = now
    return names, last_synced


@app.get("/api/towns")
async def api_towns(q: str = ""):
    """Town-name suggestions for the find-a-professional search box.

    The page used to embed the whole town list (~45 KB) in every response,
    which scrapers crawling /find-a-professional?town=... were downloading
    thousands of times a day. The box now asks for at most 8 matches as the
    person types (same substring matching and order as before).
    """
    q = (q or "").strip().lower()[:60]
    headers = {"Cache-Control": "public, max-age=3600"}
    if len(q) < 2:
        return JSONResponse([], headers=headers)
    async with get_db() as db:
        town_names, _ = await _get_cached_professionals_static_data(db)
    matches = [n for n in town_names if q in n.lower()][:8]
    return JSONResponse(matches, headers=headers)


PROF_MIN_RESULTS_INDEX = 3   # 2026-12-06 (SEO): town/trade views with fewer results than this are noindexed


@app.get("/find-a-professional", response_class=HTMLResponse)
async def find_a_professional(request: Request, trade: Optional[str] = None, town: Optional[str] = None,
                                keyword: Optional[str] = None, page: int = 1):
    trade = trade or None
    town = (town or "").strip() or None
    keyword = _normalize_keyword(keyword)
    has_filter = bool(trade or town or keyword)

    PAGE_SIZE = 50
    page = max(1, page)
    offset = (page - 1) * PAGE_SIZE

    professionals = []
    total_count = 0

    if has_filter:
        async with get_db() as db:
            total_count = await db.fetchval("""
                SELECT COUNT(*)
                FROM professionals p
                JOIN towns t ON t.id = p.town_id
                WHERE ($1::text IS NULL OR p.trade_category = $1)
                AND ($2::text IS NULL OR t.name ILIKE '%' || $2 || '%')
                AND ($3::text IS NULL OR p.company_name ILIKE '%' || $3 || '%')
            """, trade, town, keyword)

            professionals = await db.fetch("""
                SELECT p.id, p.company_name, p.trade_category, p.postcode,
                       p.address, p.lat, p.lng, p.incorporated_date,
                       t.name AS town_name, t.slug AS town_slug, t.county
                FROM professionals p
                JOIN towns t ON t.id = p.town_id
                WHERE ($1::text IS NULL OR p.trade_category = $1)
                AND ($2::text IS NULL OR t.name ILIKE '%' || $2 || '%')
                AND ($3::text IS NULL OR p.company_name ILIKE '%' || $3 || '%')
                ORDER BY t.name, p.trade_category, p.company_name
                LIMIT $4 OFFSET $5
            """, trade, town, keyword, PAGE_SIZE, offset)

    async with get_db() as db:
        _town_names, last_synced = await _get_cached_professionals_static_data(db)

    professionals = [dict(r) for r in professionals]
    for p in professionals:
        p["trade_label"] = PROFESSIONAL_TRADE_LABELS.get(p["trade_category"], p["trade_category"])

    map_markers = [
        {
            "id": p["id"],
            "lat": p["lat"],
            "lng": p["lng"],
            "company_name": p["company_name"],
            "trade_label": p["trade_label"],
            "town_name": p["town_name"],
        }
        for p in professionals
        if p.get("lat") is not None and p.get("lng") is not None
    ]

    # 2026-12-06 (SEO): filtered views with few or no results are thin; keyword searches are never indexed. A town or trade view
    # canonicalises to itself, so ?town=X&utm=... style variants collapse onto one URL.
    _noindex = bool(has_filter and (keyword or total_count < PROF_MIN_RESULTS_INDEX or page > 1))
    _canon = "https://www.planfind.co.uk/find-a-professional"
    if not keyword and (trade or town):
        from urllib.parse import urlencode as _ue
        _q = {k: v for k, v in (("trade", trade), ("town", town)) if v}
        _canon += "?" + _ue(_q)
    return render("find_a_professional.html", {
        "request": request,
        "noindex": _noindex,
        "canonical_url": _canon,
        "professionals": professionals,
        "total": len(professionals),
        "map_markers": map_markers,
        "trade": trade,
        "town": town,
        "keyword": keyword or "",
        "trade_options": PROFESSIONAL_TRADE_LABELS,
        "last_synced": last_synced,
        "has_filter": has_filter,
        "page": page,
        "total_count": total_count,
        "total_pages": max(1, (total_count + PAGE_SIZE - 1) // PAGE_SIZE),
    })


@app.post("/api/alert")
async def create_alert(
    request: Request,
    background_tasks: BackgroundTasks,
    email: str = Form(...),
    postcode: str = Form(...),
    radius_miles: float = Form(1.0),
    frequency: str = Form("weekly"),
):
    # 2026-11-25: was `int`, so the form's 0.25 / 0.5 mile options failed validation and nothing was saved. The column holds
    # whole miles, so anything under 1 is stored as 1.
    radius_miles = max(1, min(int(round(radius_miles)), 5))
    if frequency not in ("weekly", "daily", "instant"):
        frequency = "weekly"
    postcode = postcode.strip().upper()
    location = await postcode_lookup(postcode)
    if not location:
        raise HTTPException(400, "Invalid postcode")

    async with get_db() as db:
        existing = await db.fetchrow(
            "SELECT id, confirmed FROM alert_subscriptions WHERE email=$1 AND postcode=$2",
            email, postcode
        )
        if existing:
            if not existing["confirmed"]:
                # 2026-11-25: sign-ups that never got (or lost) the confirmation email can ask again by submitting the form again
                from app.alerts import send_confirmation
                background_tasks.add_task(send_confirmation, email, postcode)
                return {"ok": True, "message": "We've sent a fresh confirmation email. Please check your inbox (and spam)."}
            return {"ok": True, "message": "You already have an alert for this postcode."}

        await db.execute("""
            INSERT INTO alert_subscriptions
                (email, postcode, lat, lng, radius_miles, frequency)
            VALUES ($1,$2,$3,$4,$5,$6)
        """, email, postcode, location["lat"], location["lng"],
            radius_miles, frequency)

    from app.alerts import send_confirmation
    background_tasks.add_task(send_confirmation, email, postcode)

    return {"ok": True, "message": "Check your email to confirm your alert."}


@app.get("/pricing", response_class=HTMLResponse)
async def pricing(request: Request):
    council_count = app_count = None
    try:
        async with get_db() as db:
            council_count, app_count = await _get_cached_homepage_stats(db)
    except Exception:
        pass  # the page renders fine without the counts
    return render("pricing.html", {"request": request, "council_count": council_count, "app_count": app_count})


# ---------------------------------------------------------------------
# 2026-11-27: private "interest" dashboard at /admin/interest.
# Needs ADMIN_PASSWORD set on Render (any username). With it unset the pages return 404.
# Optional ADMIN_IGNORE_EMAILS (comma-separated) hides your own test addresses.
# ---------------------------------------------------------------------
import base64 as _b64
import secrets as _secrets


def _admin_check(request: Request):
    """None = admin disabled, True = allowed, False = wrong or missing password."""
    pw = os.environ.get("ADMIN_PASSWORD", "")
    if not pw:
        return None
    h = request.headers.get("authorization", "")
    if h.lower().startswith("basic "):
        try:
            given = _b64.b64decode(h[6:]).decode("utf-8", "ignore").partition(":")[2]
        except Exception:
            return False
        return _secrets.compare_digest(given.encode(), pw.encode())
    return False


async def _admin_gate(request: Request):
    ok = _admin_check(request)
    if ok is None:
        raise HTTPException(status_code=404)
    if not ok:
        await asyncio.sleep(1)  # slows password guessing
        raise HTTPException(status_code=401, headers={"WWW-Authenticate": 'Basic realm="PlanFind admin"'})


def _admin_ignored() -> list:
    return [e.strip().lower() for e in os.environ.get("ADMIN_IGNORE_EMAILS", "").split(",") if e.strip()]


async def _safe_rows(db, sql: str, *args) -> list:
    try:
        return await db.fetch(sql, *args)
    except Exception:
        return []  # table or column missing: show an empty section instead of an error


@app.get("/admin/interest", response_class=HTMLResponse)
async def admin_interest(request: Request):
    await _admin_gate(request)
    ig = _admin_ignored()
    async with get_db() as db:
        pricing = await _safe_rows(db, "SELECT created_at, email, tier, role, note FROM pricing_waitlist WHERE NOT (lower(email) = ANY($1::text[])) ORDER BY created_at DESC LIMIT 200", ig)
        p_tier = await _safe_rows(db, "SELECT tier, count(*) AS n FROM pricing_waitlist WHERE NOT (lower(email) = ANY($1::text[])) GROUP BY tier ORDER BY n DESC", ig)
        p_role = await _safe_rows(db, "SELECT role, count(*) AS n FROM pricing_waitlist WHERE NOT (lower(email) = ANY($1::text[])) GROUP BY role ORDER BY n DESC", ig)
        trades = await _safe_rows(db, "SELECT created_at, email, trade, postcode, radius_miles FROM lead_waitlist WHERE NOT (lower(email) = ANY($1::text[])) ORDER BY created_at DESC LIMIT 200", ig)
        t_trade = await _safe_rows(db, "SELECT trade, count(*) AS n FROM lead_waitlist WHERE NOT (lower(email) = ANY($1::text[])) GROUP BY trade ORDER BY n DESC", ig)
        p_tot = await _safe_rows(db, "SELECT count(*) AS n, count(*) FILTER (WHERE created_at > now() - interval '7 days') AS n7 FROM pricing_waitlist WHERE NOT (lower(email) = ANY($1::text[]))", ig)
        t_tot = await _safe_rows(db, "SELECT count(*) AS n, count(*) FILTER (WHERE created_at > now() - interval '7 days') AS n7 FROM lead_waitlist WHERE NOT (lower(email) = ANY($1::text[]))", ig)
        a_tot = await _safe_rows(db, "SELECT count(*) AS n FROM alert_subscriptions WHERE confirmed = TRUE AND NOT (lower(email) = ANY($1::text[]))", ig)
        a_day = await _safe_rows(db, "SELECT date_trunc('day', created_at)::date AS day, count(*) AS n FROM alert_subscriptions WHERE NOT (lower(email) = ANY($1::text[])) GROUP BY 1 ORDER BY 1 DESC LIMIT 14", ig)
    a7 = sum(r["n"] for r in a_day[:7]) if a_day else None
    ctx = {
        "request": request, "ignored": ig,
        "pricing": pricing, "pricing_by_tier": p_tier, "pricing_by_role": p_role,
        "pricing_total": p_tot[0]["n"] if p_tot else 0, "pricing_7d": p_tot[0]["n7"] if p_tot else 0,
        "trades": trades, "trades_by_trade": t_trade,
        "trades_total": t_tot[0]["n"] if t_tot else 0, "trades_7d": t_tot[0]["n7"] if t_tot else 0,
        "alerts_total": a_tot[0]["n"] if a_tot else 0, "alerts_by_day": a_day, "alerts_7d": a7,
    }
    resp = render("admin_interest.html", ctx)
    resp.headers["Cache-Control"] = "no-store"
    resp.headers["X-Robots-Tag"] = "noindex, nofollow"
    return resp


@app.get("/admin/interest.csv")
async def admin_interest_csv(request: Request, table: str = "pricing"):
    await _admin_gate(request)
    ig = _admin_ignored()
    queries = {
        "pricing": ("SELECT created_at, email, tier, role, note FROM pricing_waitlist WHERE NOT (lower(email) = ANY($1::text[])) ORDER BY created_at DESC", ["created_at", "email", "tier", "role", "note"]),
        "trades": ("SELECT created_at, email, trade, postcode, radius_miles FROM lead_waitlist WHERE NOT (lower(email) = ANY($1::text[])) ORDER BY created_at DESC", ["created_at", "email", "trade", "postcode", "radius_miles"]),
    }
    if table not in queries:
        raise HTTPException(status_code=404)
    sql, cols = queries[table]
    async with get_db() as db:
        rows = await _safe_rows(db, sql, ig)
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(cols)
    for r in rows:
        w.writerow([r[c] for c in cols])
    return Response(content=buf.getvalue(), media_type="text/csv",
                    headers={"Content-Disposition": f"attachment; filename=planfind_{table}.csv",
                             "Cache-Control": "no-store", "X-Robots-Tag": "noindex"})



_PRICING_TABLE_READY = False


@app.post("/api/pricing-waitlist")
async def pricing_waitlist(
    background_tasks: BackgroundTasks,
    email: str = Form(...),
    tier: str = Form("professional"),
    role: str = Form("other"),
    note: str = Form(""),
    website: str = Form(""),
):
    """2026-11-26: waitlist for the planned paid plans. Stored in pricing_waitlist (created on first use)."""
    global _PRICING_TABLE_READY
    if website.strip():  # hidden field: only bots fill it in
        return {"ok": True, "message": "You're on the list."}
    email = email.strip().lower()
    if len(email) > 254 or not re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", email):
        raise HTTPException(status_code=400, detail="Please enter a valid email address.")
    if tier not in ("plus", "professional", "both"):
        tier = "professional"
    if role not in ("homeowner", "landlord", "builder", "architect", "developer", "other"):
        role = "other"
    note = note.strip()[:300]
    async with get_db() as db:
        if not _PRICING_TABLE_READY:
            await db.execute("""
                CREATE TABLE IF NOT EXISTS pricing_waitlist (
                    id BIGSERIAL PRIMARY KEY,
                    email TEXT NOT NULL,
                    tier TEXT NOT NULL,
                    role TEXT,
                    note TEXT,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                    UNIQUE (email, tier)
                )
            """)
            _PRICING_TABLE_READY = True
        is_new = await db.fetchval("""
            INSERT INTO pricing_waitlist (email, tier, role, note)
            VALUES ($1,$2,$3,$4)
            ON CONFLICT (email, tier) DO UPDATE SET role = EXCLUDED.role, note = EXCLUDED.note
            RETURNING (xmax = 0)
        """, email, tier, role, note or None)
    if is_new:  # a confirmation email goes out only the first time this address joins for this plan
        from app.alerts import send_waitlist_confirmation
        background_tasks.add_task(send_waitlist_confirmation, email, tier)
    return {"ok": True, "message": "You're on the list. Check your email for a confirmation."}


@app.post("/api/waitlist")
async def join_waitlist(
    email: str = Form(...),
    postcode: str = Form(...),
    council_id: int = Form(...),
):
    async with get_db() as db:
        await db.execute("""
            INSERT INTO coverage_waitlist (email, postcode, council_id)
            VALUES ($1,$2,$3)
            ON CONFLICT DO NOTHING
        """, email, postcode, council_id)
    return {"ok": True, "message": "We'll notify you when your council is covered."}


@app.get("/confirm/{token}", response_class=HTMLResponse)
async def confirm(request: Request, token: str):
    async with get_db() as db:
        result = await db.execute("""
            UPDATE alert_subscriptions SET confirmed=TRUE
            WHERE confirm_token=$1 AND confirmed=FALSE
        """, token)
    return render("confirm.html", {
        "request": request,
        "confirmed": result != "UPDATE 0"
    })


@app.get("/unsubscribe/{token}", response_class=HTMLResponse)
async def unsubscribe_confirm(request: Request, token: str):
    """Changed 2026-11-25: opening the link no longer unsubscribes. Email scanners (Outlook, corporate filters) open every
    link in a message, which would have removed people silently. The person now confirms with a button (POST below)."""
    async with get_db() as db:
        row = await db.fetchrow(
            "SELECT postcode FROM alert_subscriptions WHERE unsubscribe_token=$1", token
        )
    return render("unsubscribe_confirm.html", {
        "request": request, "found": bool(row), "token": token,
        "postcode": row["postcode"] if row else None,
    })


@app.post("/unsubscribe/{token}", response_class=HTMLResponse)
async def unsubscribe(request: Request, token: str):
    # Also answers the one-click List-Unsubscribe POST that mail apps (Gmail, Apple Mail) send from the unsubscribe button.
    async with get_db() as db:
        result = await db.execute(
            "DELETE FROM alert_subscriptions WHERE unsubscribe_token=$1", token
        )
    return render("unsubscribe.html", {
        "request": request,
        "removed": result != "DELETE 0"
    })


def _is_outline_reference(reference: str) -> bool:
    if not reference:
        return False
    last_segment = reference.strip().split("/")[-1].upper()
    return last_segment.startswith("OUT")


def _is_major(app_type: str, reference: str = "") -> bool:
    t = (app_type or "").upper()
    major_keywords = ["OUTLINE", "OUT", "MAJOR", "EIA", "HYBRID",
                      "PERMISSION IN PRINCIPLE", "PIP", "TECHNICAL DETAILS"]
    if any(k in t for k in major_keywords):
        return True
    return _is_outline_reference(reference)


def _type_badge(app_type: str, reference: str = "") -> str:
    t = (app_type or "").lower()
    if "outline" in t or "/out" in t or t.endswith("out"):
        return "outline"
    if "householder" in t or "extension" in t:
        return "householder"
    if "full" in t:
        return "full"
    if "listed" in t:
        return "listed"
    if "tree" in t:
        return "tree"
    if "advertisement" in t or "advert" in t:
        return "advert"
    if "prior" in t:
        return "prior"
    if "major" in t or "eia" in t:
        return "major"
    if _is_outline_reference(reference):
        return "outline"
    return "other"


def _status_class(status: str) -> str:
    s = (status or "").lower()
    if s in ("approved", "granted", "permitted"):
        return "approved"
    if s in ("refused", "rejected"):
        return "refused"
    # "closed" (e.g. Wiltshire, added 2026-10-17) reuses the neutral
    # withdrawn styling rather than looking like a live, pending case.
    if s in ("withdrawn", "closed"):
        return "withdrawn"
    return "pending"


def _days_ago(submitted_date) -> str:
    if not submitted_date:
        return "Unknown date"
    if isinstance(submitted_date, str):
        try:
            submitted_date = date.fromisoformat(submitted_date)
        except Exception:
            return submitted_date
    delta = (date.today() - submitted_date).days
    if delta == 0:
        return "Today"
    if delta == 1:
        return "Yesterday"
    if delta < 7:
        return f"{delta} days ago"
    if delta < 30:
        weeks = delta // 7
        return f"{weeks} week{'s' if weeks > 1 else ''} ago"
    return submitted_date.strftime("%-d %b %Y")


# Sources that mean "we are NOT scraping this council". Anything else —
# every scraper name, existing or added later — counts as covered, so a
# new scraper no longer needs a code change to stop saying "coming soon".
# (It used to be an allowlist, and every new scraper was missing from it.)
# Keep these two values in step with the same check in council.html.
NOT_COVERED_SOURCES = ("pending", "manual_link")


def _coverage_message(council, council_name: str) -> dict:
    if not council:
        return {
            "type": "unknown",
            "message": f"We couldn't identify your council from postcode data.",
        }

    source = council["coverage_source"]
    name = council["name"]
    portal = council["portal_url"] or ""

    if source and source not in NOT_COVERED_SOURCES:
        return {
            "type": "covered",
            "message": f"{name} is fully covered — results below are live.",
        }
    elif source == "manual_link":
        return {
            "type": "partial",
            "message": f"We don't yet scrape {name} automatically.",
            "portal_url": portal,
            "council_id": council["id"],
        }
    else:
        return {
            "type": "pending",
            "message": f"{name} coverage is coming soon.",
            "portal_url": portal,
            "council_id": council["id"],
        }