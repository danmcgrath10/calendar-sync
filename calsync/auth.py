"""Google OAuth (installed as an External app, 'In production', unverified) + token storage."""
from __future__ import annotations

import json
import logging
import os
from pathlib import Path

from .config import Settings

log = logging.getLogger(__name__)

SCOPES = [
    "https://www.googleapis.com/auth/calendar.events",
    "https://www.googleapis.com/auth/calendar.calendarlist.readonly",
]
KEYRING_SERVICE = "calsync"


class TokenStore:
    """Refresh tokens in the macOS Keychain (via keyring); 0600 file fallback elsewhere."""

    def __init__(self, settings: Settings):
        self.fallback = settings.data_dir / "tokens.json"
        try:
            import keyring
            from keyring.backends.fail import Keyring as FailKeyring

            self._kr = None if isinstance(keyring.get_keyring(), FailKeyring) else keyring
        except Exception:
            self._kr = None

    def _load_file(self) -> dict:
        return json.loads(self.fallback.read_text()) if self.fallback.exists() else {}

    def _save_file(self, data: dict) -> None:
        self.fallback.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.fallback.with_suffix(".tmp")
        tmp.write_text(json.dumps(data))
        os.chmod(tmp, 0o600)
        tmp.replace(self.fallback)

    def set(self, email: str, refresh_token: str) -> None:
        if self._kr:
            self._kr.set_password(KEYRING_SERVICE, email, refresh_token)
        else:
            data = self._load_file()
            data[email] = refresh_token
            self._save_file(data)

    def get(self, email: str) -> str | None:
        if self._kr:
            return self._kr.get_password(KEYRING_SERVICE, email)
        return self._load_file().get(email)


def _client_config(settings: Settings) -> dict:
    path: Path = settings.client_secret_path
    if not path.exists():
        raise FileNotFoundError(f"Put your Google OAuth client JSON at {path}")
    data = json.loads(path.read_text())
    return data.get("web") or data.get("installed")


def redirect_uri(base_url: str) -> str:
    return base_url.rstrip("/") + "/oauth/callback"


def start_flow(settings: Settings, base_url: str) -> tuple[str, str, str | None]:
    """Return (authorization_url, state, code_verifier). base_url: where the browser reached us."""
    from google_auth_oauthlib.flow import Flow

    if base_url.startswith("http://localhost") or base_url.startswith("http://127.0.0.1"):
        os.environ.setdefault("OAUTHLIB_INSECURE_TRANSPORT", "1")
    flow = Flow.from_client_secrets_file(str(settings.client_secret_path), scopes=SCOPES, redirect_uri=redirect_uri(base_url))
    url, state = flow.authorization_url(access_type="offline", prompt="consent select_account", include_granted_scopes="false")
    return url, state, getattr(flow, "code_verifier", None)


def finish_flow(settings: Settings, base_url: str, state: str, code_verifier: str | None, authorization_response: str):
    from google_auth_oauthlib.flow import Flow

    flow = Flow.from_client_secrets_file(str(settings.client_secret_path), scopes=SCOPES, state=state,
                                         redirect_uri=redirect_uri(base_url))
    if code_verifier:
        flow.code_verifier = code_verifier
    flow.fetch_token(authorization_response=authorization_response)
    return flow.credentials


def credentials_for(settings: Settings, tokens: TokenStore, email: str):
    from google.oauth2.credentials import Credentials

    refresh = tokens.get(email)
    if not refresh:
        raise PermissionError(f"no refresh token for {email}; reconnect the account")
    cfg = _client_config(settings)
    return Credentials(None, refresh_token=refresh, client_id=cfg["client_id"], client_secret=cfg["client_secret"],
                       token_uri=cfg.get("token_uri", "https://oauth2.googleapis.com/token"), scopes=SCOPES)
