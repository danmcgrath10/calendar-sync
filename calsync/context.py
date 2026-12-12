"""Wires settings, store, tokens and providers together for the CLI and web app."""
from __future__ import annotations

from dataclasses import dataclass, field

from .auth import TokenStore, credentials_for
from .config import Settings
from .executor import RunResult
from .lock import run_lock
from .providers.base import Provider
from .store import Store
from .sync import run_once


@dataclass
class Context:
    settings: Settings
    store: Store
    tokens: TokenStore | None = None
    _providers: dict[int, Provider] = field(default_factory=dict)
    factory: object = None  # optional override: account id -> Provider (tests)

    def provider(self, account_id: int) -> Provider:
        if self.factory is not None:
            return self.factory(account_id)
        if account_id not in self._providers:
            from .providers.google import GoogleProvider

            email = next(a["email"] for a in self.store.accounts() if a["id"] == account_id)
            self._providers[account_id] = GoogleProvider(credentials_for(self.settings, self.tokens, email))
        return self._providers[account_id]

    def forget_provider(self, account_id: int) -> None:
        self._providers.pop(account_id, None)

    def run(self, **kw) -> RunResult:
        with run_lock(self.settings.data_dir / "run.lock"):
            from .notify import Notifier

            kw.setdefault("notifier", Notifier(self.settings.ntfy_url))
            return run_once(self.store, self.provider, self.settings, **kw)


def build(settings: Settings | None = None) -> Context:
    settings = settings or Settings()
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    return Context(settings=settings, store=Store(settings.db_path), tokens=TokenStore(settings))
