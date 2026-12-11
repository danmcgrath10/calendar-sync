# calsync: a personal Reclaim (design, phase 1 in detail)

Status: **draft for Danny's approval** · rev 2, 2026-12-11

## 0. Scope and roadmap

The goal is now a personal, single-user Reclaim-style assistant. Calendar sync is the foundation and gets built first. Everything after it reuses the same pieces: accounts, the cached event model, tagged *managed events*, the Plan/WriteGuard executor, and purge.

| Phase | What | Why this order |
|---|---|---|
| **1. Sync** (detailed below) | Busy-block sync across Google calendars, web UI, dry-run, purge | Fixes the visible problem now, and builds every primitive later phases need |
| **2. Availability core** | A unified free/busy model over all calendars, a combined week view in the UI, push notifications (`events.watch` through Tailscale Funnel) to get changes in seconds | The scheduler needs one accurate "when am I free" source and fast reaction to changes |
| **3. Scheduler: habits, focus, buffers** | Flexible recurring blocks (lunch, gym, deep work) with an ideal time, an allowed window, min/max duration and a priority. Weekly focus-time targets. Automatic buffers before/after meetings and travel time. Blocks stay "free" while there's slack and turn "busy" as the day fills or the time gets close. | It's the biggest daily win and only needs phase 2 |
| **4. Tasks** | A task list with duration, due date and chunking (min/max chunk size), auto-scheduled into open time and re-planned when things move. Optional importers later (Todoist, Linear, GitHub issues). | Same planner as phase 3, with deadlines added |
| **5. Scheduling links** | A public booking page for specific durations and windows that respects habits and focus time | Needs a **public** endpoint (Tailscale Funnel or a small cloud front end), which is a new security surface, so it waits until the core is stable |
| **6. Outlook** (Microsoft Graph) | An Outlook provider adapter for sync and availability | Only if or when you have an Outlook calendar to connect. It can move up if that's soon. |
| **7. Smart meetings** | Recurring 1:1s and team meetings that you organize, rescheduled automatically when conflicts appear | Needs other people's free/busy, which is limited outside your own accounts. Lowest value for effort. |

### What phase 1 builds so the later phases fit

- **Managed events, not just "copies".** Every event the tool writes has a `kind` (`busy_copy`, later `habit`, `focus`, `buffer`, `task`, `booking`) and the same tag, deterministic id, audit trail and purge path. Loop prevention (§5) excludes *all* managed events from sync, so scheduled habits never get copied as if they were real meetings unless you choose that per kind.
- **Availability service.** A pure function from the cached source events to busy intervals per calendar. Recurring masters are expanded locally (python-dateutil `rrulestr` over the master's `recurrence[]`, then exceptions applied from the cache) over the scheduler's horizon, typically 4–8 weeks. Copies stay mirrored series (Danny's decision, reconfirmed in rev 2). Expansion is only for computing availability, never for writing. The expansion is checked in tests against `events.instances` for the same series. Phase 1 uses it only for dry-run previews. Phases 2–5 build on it.
- **Planner → Plan → Executor.** Sync is the first planner. The habit/task scheduler becomes a second planner that emits the same `Plan` actions into the same WriteGuard, with its own breaker limits. The scheduler starts greedy-by-priority, with OR-Tools CP-SAT reserved for later if greedy gets ugly.
- **Provider interface** stays provider-neutral, ready for Graph.

**Goals (phase 1).** Two-way sync across N calendars. Correct handling of edits, moves, cancellations and recurrence. Runs every ~5 min. Has a web UI to add and remove calendars. Has dry-run mode and a one-command purge.

**Non-goals (phase 1).** Everything in phases 2–7. Multi-user.

**Anti-goals (a failure even if it "works"):**
- Copying a copy. Any loop or exponential fan-out counts.
- Writing to or deleting from any event the tool didn't create.
- Leaking event details (title, attendees, or which calendar a block came from) to people who can see a target calendar.
- Notification spam. Copies have no attendees and no reminders, so nobody gets emailed.

## 2. Decisions

| Topic | Decision | By |
|---|---|---|
| Hosting | Python service on the Mac Studio, under launchd | Danny (B) |
| Recurrence | Mirror recurring series **as recurring series**, with per-instance overrides. No sync window. Reconfirmed after the move to Reclaim scope, so availability uses local expansion (§0). | Danny |
| All-day events | Skipped by default. Configurable per calendar. | Danny |
| Tentative / not yet answered | Copied | Danny / my call for needsAction |
| OOO, Focus time, working location, birthdays | Skipped | Danny |
| Others' events on shared calendars | Copied only if Danny organized/created it or is an attendee | Danny |
| Past events | Copies already made are left alone. Nothing new is created for events that have already ended. | my call |
| UI access | Localhost and Tailscale. Auth is Tailscale identity. | Danny / my call |
| Stack | Python 3.12, FastAPI, Jinja + htmx, SQLite, APScheduler, google-api-python-client, `keyring` | my call |

### Approaches considered (hosting)

- **A. Apps Script.** Rejected. Each script runs as one Google identity, so it can't host a multi-account UI, and there's no path to Microsoft Graph.
- **B. Local service (chosen).** Full control, one process, easy to add Graph later. The cost is that we own an OAuth client, and the service stops when the Mac does.
- **C. Cloud host (Fly or Cloud Run).** Rejected for now. It means keeping tokens on someone else's box, and it adds nothing the Mac Studio doesn't already give us.

## 3. Architecture

```
launchd ──> calsync (one process, 127.0.0.1:8787)
              ├── web (FastAPI + htmx) <── tailscale serve (HTTPS, identity headers)
              ├── scheduler (APScheduler, every 5 min, single-flight file lock)
              ├── engine (pure: source state + copy state -> Plan)
              ├── executor (applies Plan through a WriteGuard; dry-run = no writes possible)
              ├── providers/google.py (Provider interface; Graph adapter later)
              └── store (SQLite) + macOS Keychain (refresh tokens)
CLI: calsync run [--dry-run] | plan | purge [--calendar X] [--dry-run] | status | reconcile
```

- **Provider interface.** `list_calendars`, `list_changes(cal, sync_token)`, `get_instance(cal, copy_master_id, original_start)`, `insert`, `patch`, `delete`, `list_tagged(cal, owner_id)`. The engine never touches Google types directly. This is what makes Outlook a drop-in later.
- **Engine is pure.** It takes cached source events plus the copy table and returns a `Plan` (a list of create, update and delete actions). That makes it fully unit-testable with fixtures, and dry-run is just "show the plan".
- **WriteGuard.** Every mutating provider call goes through it. It refuses writes when (a) the mode is dry-run, (b) the target isn't in `CALSYNC_WRITE_ALLOWLIST` (when set; used during testing), or (c) the circuit breaker has tripped. Dry-run is enforced at the lowest layer, not by `if` statements scattered through the code.

### OAuth

- One Google Cloud project with an **External** OAuth client, published **In production** and unverified. That's fine under the 100-user cap. It means a one-time "unverified app" click-through per account, and refresh tokens that don't expire after 7 days.
- Scopes: `calendar.events` + `calendar.calendarlist.readonly`. These are the narrowest scopes that can write events to shared calendars and list them.
- Redirect URI is `https://<mac>.<tailnet>.ts.net/oauth/callback`, with `http://localhost:8787/oauth/callback` as a fallback.
- Refresh tokens live in the macOS Keychain. SQLite stores only the Keychain reference.
- **Work account.** The connect flow runs as a pre-flight. If Google returns `admin_policy_enforced` or a similar error, the account is marked *blocked by admin* in the UI and everything else keeps working. Fallback (phase 1b, only if Workspace allows external free/busy sharing): share the work calendar's free/busy with the personal account and read it with `freebusy.query`. That makes work a **source-only, interval-based** input (no event IDs, limited lookahead window). It can never be a target that way.

### Calendar roles

Each connected calendar row holds `(account, provider_calendar_id, access_role, role, enabled, filters)`.
- `access_role` comes from `calendarList` and is re-checked every run. Only `owner` or `writer` can be a **target**. `reader` or `freeBusyReader` is **source-only**. This answers the open question of who owns the shared family and friends calendars: it doesn't matter, because the tool adapts to the access it actually has.
- `role` ∈ {source, target, both}, default `both`.

## 4. Data model (SQLite)

```sql
install(id TEXT PRIMARY KEY)                -- random UUID; scopes purge to *this* install

accounts(id, provider, email, keychain_ref, status, created_at)

calendars(id INTEGER PK, account_id, provider_cal_id, name, access_role,
          role, enabled, skip_all_day, sync_token, last_full_sync, last_run_at, last_error)

source_events(calendar_id, event_id, ical_uid, etag, kind,   -- single|master|exception
              recurring_event_id, original_start, start_json, end_json, recurrence_json,
              status, eligible, ineligible_reason, updated,
              PRIMARY KEY(calendar_id, event_id))

copies(id, source_calendar_id, source_event_id, target_calendar_id, target_event_id,
       kind,                -- single|series|override|cancel_override
       synced_etag, created_at, updated_at,
       UNIQUE(source_calendar_id, source_event_id, target_calendar_id))

runs(id, started_at, finished_at, dry_run, planned_json, applied, errors)
audit(id, run_id, action, target_calendar_id, target_event_id, source_ref, result, at)
```

- `source_events` is a cache of what each source currently looks like. We need it because incremental sync delivers recurring exceptions separately from their master. It's also how we fan out the existing events when a new target is added, without having to re-list every source.

### Copy tagging

Every copy carries `extendedProperties.private`:

| key | value |
|---|---|
| `calsync` | `1` |
| `calsync_owner` | install UUID |
| `calsync_src` | internal source **calendar row id** (never an email or a name) |
| `calsync_evt` | source event id |

Opaque ids are deliberate: anyone with API access to a shared target calendar must not be able to learn which calendar a block came from.

**Deterministic event ids.** The copy's Google event id is `cs` followed by the base32hex form of `sha256(install|src_cal|src_evt|target_cal)`, truncated (allowed chars are a–v and 0–9). This gives us three things:
1. **Idempotency.** A replayed insert gets a 409 instead of a duplicate. On 409 we GET the event. If it's ours and cancelled, we patch it back to `confirmed`. If it's ours and confirmed, we just record the mapping.
2. **A second loop marker.** An event whose id starts with `cs` and decodes to our install is recognizable even if its properties got stripped.
3. **No lost mappings.** We can always recompute the target id, even if SQLite is lost.

## 5. Loop prevention (defense in depth)

An event is **never a source** if any of these holds:
1. It has `extendedProperties.private.calsync` (any owner, so even another install of this tool counts).
2. Its id is in `copies.target_event_id` for that calendar.
3. Its id matches the deterministic `cs…` pattern for this install.

Plus:
- **Invariant assertion.** The executor re-checks rules 1–3 on the source just before every insert. If it fails, it aborts the run, which shows up as an error in the UI.
- **Fixed fan-out.** Each eligible source event maps to at most `|targets| - 1` copies, and the mapping is enforced by the UNIQUE constraint.
- **Circuit breaker.** A run that plans more than `max_creates_per_run` creates (default 150) or `max_deletes_per_run` deletes (default 50) is aborted and flagged. The exceptions are a first full sync of a newly added target or a `purge`, which need explicit confirmation in the UI or CLI (`--allow-bulk`).
- **Convergence test** (in CI). Run the engine against a fake provider until it reaches a fixed point. Run #2 must plan zero actions, and feeding the tool's own output back in must plan zero creates.

## 6. Eligibility (source event → copy?)

Copy if **all** of these hold:
- `status != cancelled`
- not a copy (§5)
- `transparency != transparent`
- `eventType` is `default` or `fromGmail`. That skips outOfOffice, focusTime, workingLocation and birthday.
- not all-day, unless the calendar sets `skip_all_day = false`
- self-attendee `responseStatus != declined`. `tentative` and `needsAction` are copied.
- **Ownership rule.** If the event has attendees, Danny must be an attendee or the organizer. If it has no attendees, then either the calendar is one of his own (accessRole `owner` on his account) or `creator.self` is true. That's how mom's events for his sister stay off his availability.
- **Same-meeting dedupe.** Skip a copy into a target that already holds a non-copy event with the same `iCalUID`. That happens when he's invited from personal to work and the invite already sits on both calendars.
- the event's end is still in the future (the series end, for recurring masters)

## 7. Sync algorithm (per run)

1. **Refresh calendars.** Re-read `calendarList` per account, and update `access_role` and the "can be a target" status.
2. **Pull changes** per enabled source calendar: `events.list(singleEvents=false, showDeleted=true, maxResults=2500, syncToken?)`.
   - The full sync uses **no** timeMin/timeMax, because they can't be combined with sync tokens. Past one-off events are filtered out locally.
   - On `410 Gone`, clear the token, run a full sync, and let §7.5 reconcile everything.
   - Update the `source_events` cache (masters, exceptions and singles) and compute `eligible`.
   - Changes to *our own copies* that show up here (§5 matches) aren't sources. They mark that copy as *dirty*, to be repaired in step 4.
3. **Plan.** For each eligible source item and each writable target other than its own calendar:
   - **single** → a single Busy event with the same start and end (`dateTime` + `timeZone` copied verbatim).
   - **master** → a recurring Busy event. `recurrence[]` is copied verbatim (RRULE, EXDATE, RDATE) and `start.timeZone` is kept, which RRULE expansion requires.
   - **exception (time moved)** → patch the matching instance of our copy series. It's found with `events.instances(copyMasterId, originalStart=…)`.
   - **exception cancelled or declined** → delete that instance of the copy series. Google turns that into a cancelled exception.
   - **instance eligible but master not** (e.g. he declined the series but accepted one instance) → a standalone single copy.
   - **"This and following" edits** need no special case. Google truncates the old master's RRULE with UNTIL and creates a new master, which just becomes an update plus a create.
   - Then diff the desired state against `copies` to get create, update (only when start, end or recurrence actually changed), and delete (source gone or ineligible, target removed, or the target became read-only).
4. **Execute** through the WriteGuard, with exponential backoff on 403 `rateLimitExceeded` and 429. Each action is logged to `audit`. The **new syncToken is persisted only after its calendar's actions succeed**. A crash replays the changes, and deterministic ids make the replay harmless.
5. **Nightly reconcile.** For each target, `events.list(privateExtendedProperty=calsync_owner=<id>)`. Delete orphans (no mapping, or source no longer eligible), re-create copies that are missing (deleted by hand), and reset ones that were edited by hand.

Copy body: `summary: "Busy"`, `visibility: private`, `transparency: opaque`, `reminders: {useDefault: false}`, and no attendees, location, description, conference data or colorId. The only other fields are `start`, `end`, `recurrence` and `extendedProperties`.

## 8. Edge cases

- **Moved event (different day or time).** A plain update. **Moved to another calendar** (`organizer` change or a move in the Google UI): it shows up as a delete on one source and a create on another. The copy is deleted and re-created, and it's never a copy of itself because the target is excluded per source.
- **Source calendar removed from the UI.** Its copies on every target get deleted (the UI shows a preview with counts and asks to confirm). Any copies sitting *on* it are deleted too, if it's still writable.
- **Calendar loses write access.** It's demoted to source-only. Its copies there are left alone, since we can't delete them, and the UI shows a warning.
- **Time zones and DST.** Times are copied verbatim with `timeZone`. We never normalize to UTC for recurring events.
- **All-day toggled on an existing event.** It becomes ineligible, so the copy is deleted.
- **Huge recurring series.** One copy series per target, so there's no expansion cost.
- **Event visibility on shared targets.** Copies are private, so anyone with "see all details" access still sees only "Busy". People with free/busy access see busy.
- **API quota.** The initial fan-out could be around 1–3k inserts. It's rate-limited (about 5 writes/s), resumable, and guarded by the breaker plus a one-time confirmation.
- **Clock and race.** One run at a time thanks to a file lock. The CLI and the scheduler share that lock.

## 9. Web UI

Served by FastAPI and reachable only on 127.0.0.1. `tailscale serve --bg 8787` exposes it on the tailnet. The app requires a `Tailscale-User-Login` header that's in the allowlist (localhost requests need no header), and POSTs carry CSRF tokens.

```
Dashboard   mode [DRY-RUN | LIVE]  · last run 2m ago ✓ · next in 3m · [Run now] [Preview plan]
            planned: +3 create  ~1 update  -0 delete     breaker: ok
Calendars   Personal (owner)        both    all-day: skip   [edit] [remove…]
            Mom & sister (writer)   both                     [edit] [remove…]
            Work                    ⚠ blocked by admin       [retry]
            [+ Connect Google account]  → OAuth → pick calendars → role → preview → enable
Activity    audit log, filterable by run / calendar
Danger      [Purge all copies…] (dry-run preview + typed confirmation)
```

## 10. Safety and rollout

1. Unit and convergence tests run in CI. No network involved.
2. Connect accounts. Create 2–3 throwaway calendars (`calsync-test-*`) on the personal account through the API.
3. **Dry-run against real calendars** (read-only) to check eligibility decisions on real data.
4. **Live writes with `CALSYNC_WRITE_ALLOWLIST` = the throwaway calendars only.** Exercise create, edit, move, recurring exception, decline, delete and purge.
5. ⛔ **Stop for Danny's approval.** Then flip the real calendars to live, one target at a time.

`calsync purge` uses `privateExtendedProperty=calsync_owner=<install>` on every connected calendar. It doesn't depend on SQLite, and it never touches an event without our owner tag.

## 11. Later phases (out of scope for v1)

- Push notifications: `events.watch` needs a public HTTPS endpoint, so it would go through Tailscale Funnel. Polling stays as the fallback.
- Outlook through Graph: delta queries ≈ sync tokens, and `singleValueExtendedProperties` ≈ the tag. Graph's recurrence patterns aren't a perfect match for RRULE. Targets that can't represent a series fall back to expanded instances within a window.
- A combined free/busy view, and smart scheduling.

## 12. Left to the builder

- Exact base32hex id length and prefix (check against Google's id rules during implementation).
- Whether `events.instances(originalStart=…)` or a computed instance id is more reliable for patching overrides. Pick whichever passes the integration test.
- Breaker thresholds (the defaults above are a starting point).
