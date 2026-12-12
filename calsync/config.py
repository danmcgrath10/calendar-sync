"""Process settings (env) — mutable runtime mode lives in the DB."""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path


def _set(name: str) -> set[str] | None:
    raw = os.environ.get(name, "").strip()
    return {x.strip() for x in raw.split(",") if x.strip()} or None


@dataclass(frozen=True)
class Settings:
    data_dir: Path = field(default_factory=lambda: Path(os.environ.get("CALSYNC_DATA_DIR", "~/.calsync")).expanduser())
    # When set, writes are only allowed to these provider calendar ids (testing phase).
    write_allowlist: set[str] | None = field(default_factory=lambda: _set("CALSYNC_WRITE_ALLOWLIST"))
    # Tailscale logins allowed to use the web UI over the tailnet.
    allowed_users: set[str] = field(default_factory=lambda: _set("CALSYNC_ALLOWED_USERS") or set())
    max_creates: int = field(default_factory=lambda: int(os.environ.get("CALSYNC_MAX_CREATES", 150)))
    max_deletes: int = field(default_factory=lambda: int(os.environ.get("CALSYNC_MAX_DELETES", 50)))
    interval_minutes: int = field(default_factory=lambda: int(os.environ.get("CALSYNC_INTERVAL_MIN", 5)))
    port: int = field(default_factory=lambda: int(os.environ.get("CALSYNC_PORT", 8787)))
    # Base URL Google redirects back to after OAuth, e.g. https://mac.tailnet.ts.net
    public_url: str = field(default_factory=lambda: os.environ.get("CALSYNC_PUBLIC_URL", "http://localhost:8787"))

    # ntfy topic URL for phone alerts, e.g. https://ntfy.sh/calsync-<random>. Unset = no alerts.
    ntfy_url: str | None = field(default_factory=lambda: os.environ.get("CALSYNC_NTFY_URL") or None)

    # IANA zone for the week view (defaults to the Mac's local zone).
    display_tz: str | None = field(default_factory=lambda: os.environ.get("CALSYNC_TZ") or None)

    @property
    def db_path(self) -> Path:
        return self.data_dir / "calsync.db"

    @property
    def client_secret_path(self) -> Path:
        return self.data_dir / "client_secret.json"
