# Vision

**The sole purpose of nathanblatter.com is to help Nathan with recruiting and landing jobs and consulting opportunities.**

Every public-facing feature must plausibly move a recruiter, hiring manager, or consulting lead toward contacting/hiring Nathan — kill vanity features that don't aid landing work. Exemptions: the repo also carries internal riders that serve other purposes — the KPI subsystem is explicitly protected, and the Journal subsystem is its own project (vision: Nathan's printed book this year, then productize) and will eventually be extracted into its own repo. The **Food log** (`backend/app/routers/food.py`, flightdeck `food-tracker`) is a third internal rider: Nathan's MyFitnessPal replacement, driven by phone Shortcuts.

# Best practices (follow these on every change)

These are the conventions already established across the site. New features should match them.

## Data & content
- **No hardcoded content in components.** Anything Nathan might want to edit (certs, /now, /uses, projects, skills, about) lives in the DB with admin CRUD. Static arrays in `.tsx` files are a smell — move them to a table + router.
- **DB-backed = full CRUD + admin UI.** A new content type gets: model (`models.py`), schemas (Base/Create/Update/Response in `schemas.py`), a router with public GET + auth'd POST/PUT/DELETE, an `api.ts` client, and an admin section.
- **Seed backfills are idempotent and run before the seed guard.** Prod is already seeded (projects exist), so the `if first project: return` guard skips new data. Put backfills (`ensure_*`) above the guard and have them no-op when their own table is already populated — never overwrite admin edits.
- **Relate tables with real FKs.** Use `ForeignKey(..., ondelete=...)` + a SQLAlchemy `relationship`. Clean up dependents on delete (e.g. a cert deletes its auto-created tracked link).

## Caching
- Aggregate read endpoints (e.g. `/about-page`, `/home`) cache the assembled payload in Redis via `app.cache` with a TTL (~300s). The frontend makes **one** call per page, not N.
- **Bust the cache on every write.** Admin POST/PUT/DELETE must `await cache.delete("page:about")` (or the relevant key) so edits show immediately.
- Endpoints that must never be cached at the HTTP layer go in `_SKIP_CACHE` in `main.py`.
- **`/resume.pdf` is cached by content, not by busting** (`app/resume_cache.py`, on the shared `app/content_cache.py`). The key is a hash of the renderer's arguments, the renderer source and the tectonic version, so an admin edit is a miss on the next request and no write route has to delete anything. Anything new that feeds the PDF must go through `resume_pdf_inputs()` in `routers/seo.py`, or it will not change the key. Only LaTeX output is stored; the ReportLab fallback never is. The response is `private, no-cache` with an ETag and `CDN-Cache-Control: no-store`: browsers revalidate every time, Cloudflare never keeps it.
- **OG cards (`/og/*.png`) use the same content cache** (`_og_cache` in `routers/seo.py`: 64 cards in process memory, Redis behind it). The key is a hash of the title, subtitle and tags that are drawn plus the drawing code, so an edit shows on the next request to the origin. Anything new that is drawn on a card must be added to the `*_og_inputs()` functions, which feed both the drawing and the key. The response stays `public, max-age=86400` with an ETag; the `og:image` URL that `main.py` writes into the page carries `?v=<content hash>` (`seo.og_image_url`), so an edited post points Cloudflare and scrapers at a new URL. Generated files that need caching get a `ContentCache`, not a module-level dict.
- **The public blog list has no post bodies.** `GET /blog` returns `BlogPostListItem` rows (with a server-computed `read_minutes`) and caches them under `page:blog:list`; `?include=content` adds the bodies for a caller that needs them, and `GET /blog/{slug}` / `GET /blog/admin` are unchanged. A field the list page needs is added to `_LIST_FIELDS` in `routers/blog.py`.

## Claude usage section (/about)
- **The api never reads a transcript** (portfolio-site-115). The transcript folders are not mounted into the container, because it faces the internet and transcripts can hold pasted secrets. A launchd job on the mini (`scripts/com.nathanblatter.claude-usage.plist`, install steps in its header) runs `backend/app/claude_usage_scan.py` as a script every 30 minutes: it scans `~/.claude/projects` and `~/.claude-laptop/projects` and POSTs counts only to `POST /api/v1/claude/usage` (`X-API-KEY` = `HEALTH_INGEST_API_KEY`, read from `~/.config/deep-work.env`). The api stores that payload whole in `claude_usage_scan` (one row), adds its days to `claude_usage_days` / `claude_usage_breakdown_days` (the history that outlives the transcripts) and builds `GET /claude/usage` from the two. If the job stops, the section keeps its last numbers.
- **One file, two roles.** `claude_usage_scan.py` is imported by the api and copied to `~/bin/claude-usage-push.py` for the job, so it is standard library only and must run on Python 3.9. A change to the scan or the payload bumps `SCAN_VERSION` (the api answers 409 to an older copy) and needs the copy in `~/bin` refreshed. The payload model in `routers/claude_usage.py` forbids unknown fields: add counts there, never text or ids.
- **Project names come from one mapping.** `PROJECT_LABELS` in `backend/app/routers/claude_usage.py` renames a project (`"services-flightdeck": "flightdeck"`) or hides it from the list (`None`); a hidden project still counts in the totals. Without an entry, a project shows under the label derived from its transcript directory, minus the account name. Subagent, workflow and worktree transcripts count as their parent project, and sessions started in the home directory itself are in the totals but not in the project list.
- **Do not change `_project_key` for existing directories.** Its output is the `name` stored in `claude_usage_breakdown_days`; history older than the transcripts on disk is read back by that name. Change what is shown in `PROJECT_LABELS` / `_display_name` instead.

## Frontend loading & perf
- **Skeletons, not spinners.** Every async section renders a content-shaped skeleton (`Skeleton` component or `animate-pulse` blocks) matching the real layout's dimensions while `loading`. No layout shift.
- **Lazy-load routes.** Pages are `lazy()` + `<Suspense>` in `App.tsx`; keep new pages code-split.
- **Lazy-load images.** `<img loading="lazy">` for below-the-fold images; `decoding="async"`. Give an `onError` fallback for user-supplied/remote images.
- **Tree-shake icons.** Import named icons from `lucide-react` (never `import * as`); the curated registry is `lib/iconMap.ts`.
- **Respect motion preferences** — the app is wrapped in `<MotionConfig reducedMotion="user">`.

## Tracked links & uploads
- User-facing outbound links that should be measured go through the tracked-link system: create a `TrackedLink` and link to `/go/{slug}` (redirects + counts clicks + fires Umami/iMessage). Auto-create these as a side effect when a verify/destination URL is entered.
- Images go to object storage via `api.storage.upload(file, prefix)` → `{key, url}`. Store **both** the display `image_url` and the `image_key`. Use `FileUploadButton` in admin UIs.

## Admin UX (already built — reuse, don't reinvent)
- `useUnsavedWarning(dirty)` for unsaved-change guards, `useDragReorder` for sort_order DnD, `Toast` with an optional undo action for destructive ops, `⌘K` command palette, persisted theme/section/density. Match these patterns in new sections.

# Admin sign-in (Squawk)

`/admin/login` signs in through **Squawk**, Nathan's auth service (`SQUAWK_ISSUER`, currently
`https://squawk.nathanblatter.com`; the hostname is an env var because it was just renamed from
`auth.`). The site is registered there as an invite-only user pool (`open_signup=false`), so the
only accounts that exist are the ones Nathan provisions — "any verified user" = Nathan.

- **Flow (Hydra-style, `backend/app/routers/auth.py` + `backend/app/squawk.py`):** the page's
  "Sign in" button hits `GET /api/v1/auth/start`, which stashes a PKCE verifier + `state` in Redis
  (5 min) and 302s to Squawk `/oauth/authorize` (`scope=admin`, `resource=SQUAWK_RESOURCE`).
  Squawk parks the request and sends the browser back to `/admin/login?login_challenge=…`. The
  page then offers **passkey** (`POST /auth/passkey/begin|finish`, WebAuthn bound to
  `nathanblatter.com`) or **emailed 6-digit code** (`POST /auth/email/begin|finish`); the backend
  proxies these to Squawk `/v1/login/*` with a cached **service token** (client_credentials with
  `SQUAWK_SERVICE_ID` + `SQUAWK_CREDENTIAL`, refreshed 30 s before expiry). `finish` returns
  `redirect_to` → Squawk → `GET /auth/callback?code&state`: exchange at `/oauth/token`, verify the
  ES256 user token against Squawk's JWKS (`iss`, `aud == SQUAWK_SERVICE_ID`, `exp`, `sub` is
  `usr:…`, `email_verified`), then mint the site's own `auth_token` cookie (`app.auth.create_token`,
  `sub` = Squawk user id) and land on `/admin`. Failures redirect to `/admin/login?error=<code>`.
- **Env:** `SQUAWK_ISSUER`, `SQUAWK_SERVICE_ID`, `SQUAWK_CREDENTIAL`, `SQUAWK_CLIENT_ID`
  (public PKCE client, redirect_uri `https://nathanblatter.com/api/v1/auth/callback`),
  `SQUAWK_RESOURCE`, optional `SITE_URL`. All documented in `backend/.env.example`.
  **`SQUAWK_ISSUER` unset = no admin sign-in**: the Squawk endpoints answer 404 and the public
  site still works. There is no username/password login and no admin user in the env (removed
  2026-10-16: apps keep no identities of their own); Squawk's recovery codes are the break-glass.
- `GET /auth/config` tells the page whether Squawk is configured. The per-IP throttle
  (`LOGIN_MAX_ATTEMPTS`/`LOGIN_WINDOW_SECONDS`) applies to the Squawk proxy endpoints; Squawk has
  its own limits on top.
- **Provisioning an account** happens in the **Squawk console**, not on this site: owner →
  service `personal-site` → users → create (method passkey or email; the user then registers a
  passkey through Squawk). `~/dev/auth-service/docs/API.md` "End users" has the details.
  Revoke/disable there as well.
- **Passkey setup (first device):** a provisioned passkey account has no passkey until one is
  created, so the challenge view's third option "Set up a passkey on this device" runs
  `POST /auth/passkey/setup/begin` (email → Squawk `/v1/login/passkey/activate/begin` mails a code),
  `/setup/finish` (code → WebAuthn **creation** options + `user_id`; the code also verifies the email),
  `navigator.credentials.create`, then `/setup/register` (→ Squawk
  `/v1/users/{id}/passkeys/finish?challenge=&name=`, name = `navigator.platform`) whose `redirect_to`
  completes the parked sign-in like the other finishes. Same throttle and error mapping. A cancelled
  browser prompt consumes the code; the page asks for a new one.
- **Verify:** `cd backend && python -c "import app.main" && pytest -q tests`
  (`tests/test_auth_squawk.py` mocks Squawk with `httpx.MockTransport` and mints ES256 test tokens).

# Stripe invoice payments

The CRM is the source of truth; Stripe only collects. `backend/app/stripe_service.py` (plain httpx,
API version pinned to `2026-11-18.endive`, no SDK) + two routes in `routers/crm.py`:
- `POST /crm/public/invoices/{token}/pay` (the invoice page's "Pay online" button): makes sure an
  open, finalized Stripe invoice exists for the CRM invoice's **current balance** (line items + tax
  − payments already recorded), voiding a stale one, then returns Stripe's Hosted Invoice Page URL.
  Hosted URLs are short-lived, so they are fetched per click and never emailed. Stripe never emails
  the client (`auto_advance=false`); the CRM's own invoice email is the only one.
- `POST /crm/stripe/webhook`: Stripe-Signature HMAC checked by hand. `invoice.paid` records one
  `Payment(method=stripe, reference=<Stripe invoice id>)` (idempotent on that reference), recalcs
  status, logs to the contact timeline and iMessages Nathan. Failures, refunds, disputes and credit
  notes only page Nathan; they need a human.
- Env `STRIPE_SECRET_KEY` + `STRIPE_WEBHOOK_SECRET` (`.env.example`). Unset = feature off.
  Ids live in `crm_contact.stripe_customer_id` / `crm_invoice.stripe_invoice_id` (migration 023).
- Tax is not calculated by Stripe (Nathan's call, 2026-11-25: consulting is generally non-taxable
  in CA); the CRM's own `tax_cents` passes through as a line. Stripe planner guide:
  `iguide_61VpGeV1VEYw7Ao6X41KFRLWSAwae`. Test sandbox: `acct_1Uey4JKFRLWSAwae`.
- Local end-to-end: `stripe listen --forward-to localhost:8000/api/v1/crm/stripe/webhook` gives a
  test `whsec_`; pay with card 4242 4242 4242 4242.

# Food log (phone Shortcuts)

`backend/app/routers/food.py`, mounted at `/api/food`, with the same `X-API-KEY` (`HEALTH_INGEST_API_KEY`) as the health Shortcuts. The table is `food_log` in the KPI database and is created at startup.
- `POST /log {text, meal?}`: an LLM splits free text into items with kcal and macros. `FOOD_PROVIDER=claude|ollama` (default claude, `FOOD_MODEL=claude-haiku-5-5`, about $0.001 per log).
- `POST /barcode {barcode, servings?}`: looks the barcode up in Open Food Facts (free).
- `GET /today` returns today's totals. `DELETE /last` undoes the most recent log.
- Deleting a specific entry: `GET /choices` returns labels for today's and yesterday's entries, each ending in `#id`. `POST /delete {choice}` deletes every `#id` it finds at the end of a line, which handles the Shortcut's multi-select (it joins picks with newlines).
- **Timezone:** every Shortcut sends `at`, the phone's Current Date in ISO 8601 with its offset. The food day and the default meal come from that offset, so travel and late-night logs land on the phone's day. Without `at`, the server's `TZ` (America/Denver) is used. Log Food and Scan Food also ask which meal.
- **Saved foods** (recipes and usual orders) live in `food_saved`. `POST /saved {name, description, servings}` computes per-serving nutrition once with the LLM and upserts it by name, case-insensitive. `/log` puts the saved list in the prompt, and the model answers `{saved_id, servings}` for any match. The numbers come from the DB, scaled, and those log rows have `source=saved`.
- Every response has a `summary` string that the Shortcut shows as-is. Goals come from `FOOD_GOAL_KCAL` and `FOOD_GOAL_PROTEIN_G`.
- The phone Shortcuts are Log Food, Scan Food, Food Today, Delete Food and Save Food (Delete replaced Undo Food on 2026-11-29; `DELETE /last` is still there for API use). They live in the Shortcuts folder "Food", which backs the home-screen widget. The generator is `scripts/phone_shortcuts.py`.
- Verify: `pytest -q tests/test_food.py`.

# Spiritual log (phone Shortcuts, KPI rider)

`backend/app/routers/spiritual.py`, mounted at `/api/spiritual`, with the same `X-API-KEY` as the food and health Shortcuts. Every call sends `at`, the phone's clock with its offset, so "today" and "Sunday" are the phone's.
- `POST /church`: on a Sunday it sets `kpi_daily_log.church = true`; any other day it increments `church_activity`. It also writes a row to `spiritual_log`.
- `POST /scripture/start` and `POST /scripture/end {notes}` time a study session. A start that's never ended is ignored after 6 h; an end with no running timer still counts. Ending sets `scripture = true` and adds to `scripture_minutes`. If a study plan is active, chapters named in the notes are marked read.
- Plans: `GET /plan`, `POST /plan {finish}` and `POST /plan/read {text}`. A Book of Mormon plan covers all 239 chapters, paced evenly from its start to its finish date. Tables are `study_plan` and `study_plan_read`.
- References are parsed deterministically ("Alma 32-34", "Mosiah 4 and 5", "1 Ne 3", "Hel 5:12"). The LLM is used only when free-text notes contain none.
- Prayer stays on the older `/api/prayer` (the "Pray" Shortcut). Phone Shortcuts: Church, Start Scripture, End Scripture, Study Plan and New Study Plan, in the Shortcuts folder "Spiritual". Verify with `pytest -q tests/test_spiritual.py`.

# Time lock (Screen Time passcode)

`backend/app/routers/timelock.py`, at `/api/timelock/{name}`. Lock name: `screen-time`. Nathan's design (2026-11-29): one press of the "Unlock Code" Shortcut starts a 20-minute countdown. Then the supervised `timelock` loop (every 30 s) iMessages him the code and files a high-priority flightdeck task, "Rotate the Screen Time passcode". A used code is burned, and agents should nag him until it's rotated.
- `POST` starts the countdown or reports what's left. It never returns the code. Key: the Shortcuts' `X-API-KEY` (`HEALTH_INGEST_API_KEY`).
- `PUT {secret}` sets the code. That's done from the Mac only, with `X-API-KEY` set to `TIMELOCK_ADMIN_API_KEY`: a separate key that lives only in `.env.prod` on the mini. The Shortcut key is refused (401), and so is every PUT while the variable is unset. Never put this key in a Shortcut, and never print it or the code in chat.
- The table is `time_lock` in the KPI database. Rotation steps are in the module docstring.
- **Shared-key endpoints fail closed.** Every `X-API-KEY` / `X-KPI-API-KEY` check goes through `app.auth.api_key_matches` (unset or empty variable = 401 for every request, constant-time compare). A new keyed route uses a `Depends` on one of the existing `_verify_*` functions or a new one built on that helper, never `header != os.getenv(...)`. `tests/test_api_key_checks.py` lists every keyed route and fails when one is added without a guard it knows.

# Repo location

- **Canonical checkout: `~/dev/Personal-Site`.** `~/Desktop/Personal-Site` is only a symlink to it (moved 2026-09-19). iCloud Drive syncs ~/Desktop and evicts files, which hung `npx`/`eslint`/`vite` locally and blocked the CI runner's file opens for six hours. Never clone or build under ~/Desktop or ~/Documents.

# CI/CD

- **Org:** github.com/nathanblatter
- **Runner:** Native macOS GitHub Actions runner on Mac Mini (launchd service at ~/actions-runner)
- **Deploy trigger:** Push to `main` branch
- **Deploy workflow:** `.github/workflows/deploy.yml` — checks out the pushed SHA into the runner workspace, runs the gates (eslint, tsc + vite build, image import smoke-checks, pytest inside the built api image), then zero-downtime compose rollout + seed. `--project-directory` points at `~/deploy/Personal-Site/backend` only to resolve `.env.prod` — that copy lives **outside iCloud** on purpose (the runner is launchd-spawned and iCloud blocks its file opens: Aug 29 EDEADLK failure, Sep 19 six-hour hang). If you rotate a secret, update `~/deploy/Personal-Site/backend/.env.prod`; the `backend/.env.prod` in this checkout is for local use.
- **PR checks:** `.github/workflows/pr-checks.yml` runs the same gates on every pull request, as separate checks (`lint`, `build`, `pytest`, `worker-image`): eslint, tsc + vite build, the api and worker image builds with their import smoke-checks, and pytest inside the built api image. No rollout, seed or secrets. A gate added to deploy.yml gets added there too.
- **PR checks never run on the mini.** The repo is public, so those jobs use GitHub-hosted `ubuntu-latest` runners with a read-only token. Never put `self-hosted` or `pull_request_target` in a workflow a pull request can trigger.
- **Commit completeness matters:** the 2026-08-01 failed deploy was a partial commit (main.py imported `routers/privacy.py` which was never `git add`ed). The import smoke-check in deploy.yml now catches this before rollout — but always `git status` before pushing.
- **Secrets:** `~/deploy/Personal-Site/backend/.env.prod` on the Mac mini (prod, non-iCloud); `backend/.env.prod` here is a gitignored local copy
- **Infrastructure:** Docker Compose (`backend/docker-compose.prod.yml`). The api image serves the API and the built frontend (`frontend/dist` is copied into the image, so the Docker build context is the repo root). The site database (`DATABASE_URL`, from `.env.prod`) is Cloud SQL through the `cloudsql-proxy` service; the KPI and journal databases are on the mini's shared Postgres. The api and journal-worker reach them as the `portfolio_app` role, which owns only `kpi` and `journal` and cannot read any other project's tables; both DSNs (`DATABASE_URL_KPI`, `DATABASE_URL_JOURNAL`) live in `.env.prod`, never in the compose file.
- **No hand deploys:** there is no deploy script. Production changes only by pushing to `main`; `backend/docker-compose.yml` is for local development only.
