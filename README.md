# calsync

A personal, Reclaim-style calendar assistant. **Phase 1** copies every real event on each connected Google calendar to all the others, as private, opaque **"Busy"** blocks, so each calendar shows your true availability.

- Design: [`docs/specs/2026-12-11-calendar-sync-design.md`](docs/specs/2026-12-11-calendar-sync-design.md) (roadmap in §0)
- Plan: [`docs/plans/2026-12-11-phase1-sync.md`](docs/plans/2026-12-11-phase1-sync.md)

## Safety model

- **Dry-run by default.** A new install never writes until you type `LIVE` in the UI (or pass `calsync run --live`).
- **`CALSYNC_WRITE_ALLOWLIST`** (comma-separated calendar ids). When it's set, writes go only to those calendars. Use it with throwaway calendars during testing.
- **Circuit breaker.** More than 150 creates or 50 deletes in one run aborts before anything is written. Re-run with bulk allowed once you've reviewed the plan.
- **Loop guards.** Copies are tagged, use deterministic ids (`cs00…`), and are never treated as sources. The executor re-checks this before every insert, and halts sync entirely if the check ever fails.
- **Ownership check.** It only ever modifies or deletes events tagged with this install's owner id.
- **`calsync purge --yes`** deletes everything this install created. It works from Google's own index (private extended property), not the local DB.

## Setup (Mac Studio)

1. **Google Cloud.** Create a project, enable the *Google Calendar API*, and configure the OAuth consent screen as **External**. Add the scopes `.../auth/calendar.events` and `.../auth/calendar.calendarlist.readonly`, then **Publish app → In production**. Leave it unverified. That's fine for personal use, and refresh tokens won't expire after 7 days.
2. Create an **OAuth client ID** of type *Web application* with these redirect URIs:
   - `https://<mac>.<tailnet>.ts.net/oauth/callback`
   - `http://localhost:8787/oauth/callback`

   Download the JSON to `~/.calsync/client_secret.json`.
3. Install:
   ```bash
   git clone https://github.com/danmcgrath10/calendar-sync && cd calendar-sync
   python3 -m venv .venv && .venv/bin/pip install -e '.[dev]'
   .venv/bin/pytest
   ```
4. Run it. For a first test, run it in the foreground; for the long term, use the LaunchAgent in `deploy/`.
   ```bash
   CALSYNC_PUBLIC_URL=http://localhost:8787 .venv/bin/calsync serve
   tailscale serve --bg 8787          # exposes https://<mac>.<tailnet>.ts.net on your tailnet only
   ```
   For tailnet access, set `CALSYNC_ALLOWED_USERS` to your Tailscale login. Requests without an allowlisted `Tailscale-User-Login` header are rejected, unless they come straight to `localhost`.
5. Open the UI → **Calendars → Connect Google account** → pick calendars. Read-only calendars are added as source-only automatically.

## CLI

```
calsync serve                       # UI + scheduler (every CALSYNC_INTERVAL_MIN, default 5)
calsync plan                        # pull + print what would change
calsync run [--dry-run|--live] [--allow-bulk]
calsync purge [--calendar ID] [--yes]
calsync status | clear-halt
```

## Env

| var | default | |
|---|---|---|
| `CALSYNC_DATA_DIR` | `~/.calsync` | DB, client secret, logs |
| `CALSYNC_PUBLIC_URL` | `http://localhost:8787` | OAuth redirect base |
| `CALSYNC_ALLOWED_USERS` | — | Tailscale logins allowed over the tailnet |
| `CALSYNC_WRITE_ALLOWLIST` | — | restrict writes to these calendar ids |
| `CALSYNC_MAX_CREATES` / `CALSYNC_MAX_DELETES` | 150 / 50 | breaker |
| `CALSYNC_INTERVAL_MIN` | 5 | schedule |
| `CALSYNC_NTFY_URL` | — | ntfy topic URL for alerts when a run errors, pauses (breaker) or halts; counts only, no event details. Test with `calsync notify-test` |
