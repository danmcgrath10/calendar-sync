# calsync

A personal, Reclaim-style calendar assistant. **Phase 1** copies every real event on each connected Google calendar to all the others, as private, opaque **"Busy"** blocks, so each calendar shows your true availability.

- Design: [`docs/specs/2026-12-11-calendar-sync-design.md`](docs/specs/2026-12-11-calendar-sync-design.md) (roadmap in §0)
- Plan: [`docs/plans/2026-12-11-phase1-sync.md`](docs/plans/2026-12-11-phase1-sync.md)

> **Cloning:** this repo uses Git's SHA-256 object format. Use git ≥ 2.29 and a fresh clone. An old SHA-1 clone can't push to it.

## What gets copied

Every event on a calendar set to **Reads** or **Both** is copied to every calendar set to **Writes** or **Both**, except:

- copies themselves (never copied again; see loop guards below)
- events you declined, events marked *free*, cancelled or ended events
- all-day events (configurable per calendar)
- out-of-office, focus time, working location and birthday events
- on shared calendars, other people's events you aren't attending (unless *Copy events other people added* is on). Your own events count even when Google omits the `self` flag, because they're matched by your account's email.

Copies are private and opaque, titled **"Busy"**, or **"Busy (label)"** if you set a *Name on copies* for the source calendar. They have no guests, location, description or reminders, and are written with `sendUpdates=none`. Recurring events are mirrored as recurring series, including moved and cancelled occurrences.

## Safety model

- **Dry-run by default.** A new install never writes until you type `LIVE` in the UI (or pass `calsync run --live`).
- **`CALSYNC_WRITE_ALLOWLIST`** (comma-separated calendar ids). When it's set, writes go only to those calendars. Use it with throwaway calendars during testing.
- **Circuit breaker.** More than 150 creates or 50 deletes in one run aborts before anything is written. Re-run with bulk allowed once you've reviewed the plan.
- **Loop guards.** Copies are tagged, use deterministic ids (`cs00…`), and are never treated as sources. The executor re-checks this before every insert, and halts sync entirely if the check ever fails.
- **Ownership check.** It only ever modifies or deletes events tagged with this install's owner id.
- **`calsync purge --yes`** deletes everything this install created. It works from Google's own index (private extended property), not the local DB.

## The UI

Reach it at `http://localhost:8787` on the Mac, or `https://<mac>.<tailnet>.ts.net` from your phone. On iPhone, *Share → Add to Home Screen* opens it full-screen like an app.

- **Week** (home): a one-line status with last and next check and a **Check now** button, then the next 7 days of busy time in each calendar's Google colour. Dots mark where each copy sits; a hollow dot means it isn't copied yet. Below that: what the next check would do, recent checks (repeats folded into one line), and **Going live**, which lists each calendar that would receive copies and how many.
- **Calendars**: a reads → writes overview, a *Reads / Writes / Both* control per calendar, *Name on copies*, filters, and connecting Google accounts.
- **Activity**: what each check wrote, in plain words, grouped by check.
- **Clean up**: deletes every copy calsync made, with counts per calendar, then switches back to dry-run. Your own events are never touched. `calsync purge --calendar ID` does one calendar.

## Setup (Mac Studio)

1. **Google Cloud.** Create a project, enable the *Google Calendar API*, and configure the OAuth consent screen as **External**. Add the scopes `.../auth/calendar.events` and `.../auth/calendar.calendarlist.readonly`, then **Publish app → In production**. Leave it unverified. That's fine for personal use, and refresh tokens won't expire after 7 days.
2. Create an **OAuth client ID** of type *Web application* with these redirect URIs:
   - `https://<mac>.<tailnet>.ts.net/oauth/callback`
   - `http://localhost:8787/oauth/callback`

   Download the JSON to `~/.calsync/client_secret.json`.
3. Install. Use Python 3.12+ that lives **outside** `~/Documents`, `~/Desktop` and `~/Downloads` (for example `brew install python@3.12` or `uv python install 3.12`). Otherwise macOS shows a folder-access prompt that blocks the LaunchAgent at boot.
   ```bash
   git clone https://github.com/danmcgrath10/calendar-sync && cd calendar-sync
   python3.12 -m venv .venv && .venv/bin/pip install -e '.[dev]'
   .venv/bin/pytest
   ```
4. Run it. For a first test, run it in the foreground; for the long term, use the LaunchAgent in `deploy/`.
   ```bash
   CALSYNC_PUBLIC_URL=http://localhost:8787 .venv/bin/calsync serve
   tailscale serve --bg 8787          # exposes https://<mac>.<tailnet>.ts.net on your tailnet only
   ```
   For tailnet access, set `CALSYNC_ALLOWED_USERS` to your Tailscale login. Requests without an allowlisted `Tailscale-User-Login` header are rejected, unless they come straight to `localhost`.
5. Open the UI → **Calendars → Connect Google account** → pick calendars. Read-only calendars are added as *Reads* only automatically.
6. **Start at login.** Copy `deploy/com.calsync.agent.plist` to `~/Library/LaunchAgents/`, fill in the `REPLACE_ME` paths and env vars, then:
   ```bash
   launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.calsync.agent.plist
   launchctl print gui/$(id -u)/com.calsync.agent | grep state   # should say running
   ```
   It's a LaunchAgent, not a daemon, so it can read your login Keychain. Logs go to `~/.calsync/calsync.log`.

## Testing and going live

1. `pytest` covers the engine, loop guards, breaker, purge, web auth and views (CI runs it on every push).
2. **Dry run on real data.** Leave the mode on dry-run and check the plan on the Week page.
3. **Live test on throwaway calendars.** Create two empty calendars, set your real calendars to *Reads* only, set `CALSYNC_WRITE_ALLOWLIST` to the two test calendar ids, then run:
   ```bash
   .venv/bin/python scripts/live_e2e.py --source <row id of test 1> --target <row id of test 2>
   ```
   It refuses to run unless the allowlist is exactly those two calendars. It checks create, edit, move, cancel, restoring hand-deleted copies, the loop guard and the breaker, then cleans up after itself.
4. **Go live.** Clean up the test calendars, set your real calendars back to *Both*, remove `CALSYNC_WRITE_ALLOWLIST`, restart, and type `LIVE`. If the first run is over the breaker limit, use "Allow this many changes and check again".

## CLI

```
calsync serve                       # UI + scheduler (every CALSYNC_INTERVAL_MIN, default 5)
calsync plan                        # pull + print what would change
calsync run [--dry-run|--live] [--allow-bulk]
calsync purge [--calendar ID] [--yes]
calsync status | clear-halt
calsync notify-test                 # send a test alert to CALSYNC_NTFY_URL
```

## Env

| var | default | |
|---|---|---|
| `CALSYNC_DATA_DIR` | `~/.calsync` | DB, client secret, logs |
| `CALSYNC_PUBLIC_URL` | `http://localhost:8787` | OAuth redirect base |
| `CALSYNC_ALLOWED_USERS` | — | Tailscale logins allowed over the tailnet |
| `CALSYNC_WRITE_ALLOWLIST` | — | restrict writes to these calendar ids |
| `CALSYNC_MAX_CREATES` / `CALSYNC_MAX_DELETES` | 150 / 50 | breaker |
| `CALSYNC_INTERVAL_MIN` | 5 | minutes between checks (the Studio uses 10) |
| `CALSYNC_NTFY_URL` | — | ntfy topic URL for alerts when a run errors, pauses (breaker) or halts; counts only, no event details. Test with `calsync notify-test` |
