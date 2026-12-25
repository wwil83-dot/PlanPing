# PlanFind (planfind.co.uk): notes for AI agents

Last updated 2026-12-25. Written by Claude together with the owner so that a fresh agent session has the context a long chat would have.
If something here is out of date, say so in your report; do not silently rely on it.

## Hard rules (the owner is often away and only has a phone)
- Work on a new branch and open a pull request. NEVER push to `main`, never merge a pull request yourself, never force-push.
- Only change files under `scrapers/` and `.github/workflows/`. Do NOT touch `app/` (the live website), `migrations/`, `render.yaml`, or anything about the database, secrets, billing or DNS. If a fix needs one of those, describe it in the pull request and stop.
- Never print, copy or commit secrets, tokens or proxy URLs. Secrets live in GitHub Actions secrets and Render env vars.
- Do not start (dispatch) or cancel workflow runs unless the owner asked in that session.
- Keep every pull request small (one council or one scraper), explain the cause in plain words in the first lines, and say what you did NOT test.
- Compile-check any Python you change (`python -m py_compile file.py`) and check workflow YAML parses before opening the pull request.
- If unsure, report and ask. The owner would rather get a short question than a wrong change.

## What the project is
UK planning-applications site: FastAPI + asyncpg + Jinja2 on Render, Supabase Postgres, about 341 councils. Scrapers run as GitHub Actions jobs and write to Supabase.
Repo layout: `app/` website; `scrapers/` one scraper per platform plus council config files; `.github/workflows/scraper.yml` runs everything; `tests/`; `migrations/`.

## How scrapers are triggered
- `scraper.yml` is started by cron-job.org calling `workflow_dispatch` with an input `job`. Most triggers are groups named like `group_0713_early`, `group_0837_morning3`, `group_0954_alerts`; a group fans out to several jobs. Individual jobs can also be run by name. New job names must also be added to the `options:` list of the `job` input.
- Self-hosted runner label `uk-runner` (a single DigitalOcean London machine): its jobs queue behind each other, so a job can start hours after its trigger. A queued job is normal; a job killed by "The runner has received a shutdown signal" means the machine/runner restarted (seen 25 Dec); it refills on the next run.
- Jobs that need no browser or UK address run on `ubuntu-latest`.
- Most scrapers look back 14 days (Northgate servlet 30, NEC 2 months), so a council being down for a few days refills by itself. Do not "fix" a short outage by hand.

## Daily monitoring already in place
- `daily_digest` job (09:54 UTC group, `scrapers/daily_digest.py`): emails the owner every morning: live / amber / red councils by days since `councils.last_saved_at`. No email = the job failed.
- A scheduled Claude task ("PlanFind daily run check", 11:43 UK) reads the last 30 hours of Actions runs and reports failed jobs. It is report-only.
- Coverage map colours (site `app/main.py` + `app/templates/index.html`): green saved within 2 days, amber 3 to 9, red 10+, grey = not covered or the council name does not match the ONS boundary name. A council appears only if `coverage_source` is not pending / none / manual_link and it has applications. Name mismatches are fixed with `COUNCIL_NAME_ALIASES` in `index.html` (a website file: tell the owner, do not edit).

## Scrapers by platform
- Idox browser scraper `idox_scraper.py` (Playwright) + `idox_councils.py`; 8 batches, jobs `scrape_idox_a` to `h` (some on odd or even days; `e2`, `e3`, `f`). Silent when a portal returns 0 results: `last_saved_at` only moves when rows are saved.
- Idox HTTP scraper `idox_http_scraper.py` (curl_cffi through Webshare proxies, secrets `PROBE_PROXY_URLS`, `PROBE_PROXY_URLS_2`). Big 18-council run triggered 07:13 (starts later because of the queue), a small direct-connection run at 08:37. `FLAKY_SERVERS` (set of council ids) turns a council's timeouts, 403/404 and SSL errors into info lines instead of a red run. Adding a council id there is the standard, low-risk fix for a council whose own server is down or blocks us.
- getApplications `getapplications_scraper.py` + `getapplications_councils.py` (AWS WAF portals, proxies via `GA_PROXY_URLS`), every 3 days.
- Agile Applications `agileapplications_scraper.py` + `agileapplications_councils.py` (Angular portals; tuples of name, slug, optional base URL).
- NEC platform `nec_scraper.py`, driven by env `NEC_BASE_URL`, `NEC_COUNCIL_NAME`, `NEC_COUNCIL_ID`: Hounslow, Hammersmith & Fulham, Hartlepool (moved here 19 Dec 2026; old Northgate scraper cannot read it).
- Northgate servlet `northgate_servlet_scraper.py` + `northgate_servlet_councils.py`: High Peak, Staffordshire Moorlands. Each council gets a share of a 20-minute budget; it gives up on a council whose search form is missing.
- Others: Eastbourne `eastbourne_scraper.py` (Civica API; its host `gtest.lewes-eastbourne.gov.uk` timed out 24 and 25 Dec; now an info line), Kensington & Chelsea (use job `kensington_nightly`; NEVER run `kensington_scraper`, a costly backfill), Waverley, Mole Valley, OcellaWeb and others.
- Ignore Idox failures for Powys (covered by Arcus).

## Expected noise (do not raise as problems)
North Norfolk (incomplete certificate chain), Powys, Cornwall, King's Lynn (council outage in Dec), Bradford (403s), East Riding (proxies cannot open a tunnel), Swindon (portal 404 on 20 Dec) show as info lines or timeouts. Great Yarmouth fails in the OcellaWeb job and is covered by getApplications. Old duplicate council rows named "... LBC" with no data (ids 40, 42, 44, 53, 60, 61) are to be left alone.

## Useful council ids
Harrow 239, Merton 233, Islington 244, Redbridge 225, Richmond upon Thames 235, Wandsworth 75 (not covered yet), Camden 25, Hammersmith & Fulham 266, Kensington and Chelsea 45, Pembrokeshire 545, Great Yarmouth 305, South Cambridgeshire 307, Cambridge City 415, North Norfolk 386, King's Lynn 385, Hartlepool 481, High Peak 482, Staffordshire Moorlands 483, Eastbourne 569, Swindon 70, East Riding 475.

## Diagnosing a red run
`gh run list --repo wwil83-dot/planping --limit 40 --json databaseId,conclusion,status,createdAt`, then `gh run view <id> --json jobs`, then read only the useful tail of the failed job log with `gh run view --job <job id> --log`. Typical causes seen: the council's own portal down or blocking (transient); the portal moved to a new system (Hartlepool); a header or field name changed (Islington "address" vs "location"); a portal slug changed (Pembrokeshire); runner restart; proxy or ScraperAPI credits.

## Bandwidth and bots
`app/main.py` has a bandwidth middleware: blocked user agents, an `EXTRA_BLOCKED_IPS` Render env var (exact IPs or prefixes ending in a dot), a per-IP rate limit, and a `robots.txt` with a Bing crawl-delay. These are website files and Render settings: report bandwidth problems, do not change them.

## File and style conventions
- Some files use Windows line endings (CRLF), for example `app/main.py`, `app/templates/index.html` and `scrapers/northgate_servlet_scraper.py` (check with `grep -c $'\r' file`). Preserve the existing line endings; a whole-file diff means you rewrote them.
- The owner prefers short plain-English reports, one change at a time, and a log back to confirm it worked.
