# -*- coding: utf-8 -*-
"""Twitch OAuth2 Authorization-Code-Flow für die Dropdex-Desktop-App."""
import os
import time
import secrets
from pathlib import Path
from typing import Any, Dict, Optional
from urllib.parse import urlencode

import requests


def _load_dotenv() -> None:
    """Lädt lokale KEY=VALUE-Einträge aus .env ohne zusätzliche Abhängigkeit."""
    path = Path(__file__).resolve().with_name(".env")
    if not path.is_file():
        return
    try:
        for raw_line in path.read_text(encoding="utf-8-sig").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            key, value = key.strip(), value.strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in ('"', "'"):
                value = value[1:-1]
            if key and key not in os.environ:
                os.environ[key] = value
    except OSError:
        pass


_load_dotenv()

CLIENT_ID = os.environ.get("TWITCH_CLIENT_ID", "").strip()
CLIENT_SECRET = os.environ.get("TWITCH_CLIENT_SECRET", "").strip()
REDIRECT_URI = os.environ.get(
    "TWITCH_REDIRECT_URI",
    "http://127.0.0.1:8786/auth/twitch/callback",
).strip()

AUTHORIZE_URL = "https://id.twitch.tv/oauth2/authorize"
TOKEN_URL = "https://id.twitch.tv/oauth2/token"
USERS_URL = "https://api.twitch.tv/helix/users"
SCOPES = ["user:read:email"]

_PENDING_STATES: Dict[str, float] = {}
_STATE_TTL_SECONDS = 600


def is_configured() -> bool:
    return bool(
        CLIENT_ID
        and CLIENT_SECRET
        and REDIRECT_URI
        and "DEINE_" not in CLIENT_ID
        and "DEINE_" not in CLIENT_SECRET
    )


def _cleanup_states() -> None:
    now = time.time()
    expired = [state for state, created in _PENDING_STATES.items()
               if now - created > _STATE_TTL_SECONDS]
    for state in expired:
        _PENDING_STATES.pop(state, None)


def get_login_url() -> str:
    if not is_configured():
        raise RuntimeError("TWITCH_CLIENT_ID und TWITCH_CLIENT_SECRET sind noch nicht konfiguriert.")
    _cleanup_states()
    state = secrets.token_urlsafe(24)
    _PENDING_STATES[state] = time.time()
    params = {
        "client_id": CLIENT_ID,
        "redirect_uri": REDIRECT_URI,
        "response_type": "code",
        "scope": " ".join(SCOPES),
        "state": state,
    }
    return f"{AUTHORIZE_URL}?{urlencode(params)}"


def verify_state(state: Optional[str]) -> bool:
    if not state:
        return False
    _cleanup_states()
    return _PENDING_STATES.pop(state, None) is not None


def exchange_code_for_token(code: str) -> Optional[str]:
    if not is_configured() or not code:
        return None
    try:
        response = requests.post(
            TOKEN_URL,
            data={
                "client_id": CLIENT_ID,
                "client_secret": CLIENT_SECRET,
                "code": code,
                "grant_type": "authorization_code",
                "redirect_uri": REDIRECT_URI,
            },
            timeout=15,
        )
    except requests.RequestException:
        return None
    if response.status_code != 200:
        return None
    try:
        return response.json().get("access_token")
    except (ValueError, AttributeError):
        return None


def get_twitch_user(access_token: str) -> Optional[Dict[str, Any]]:
    if not access_token or not is_configured():
        return None
    try:
        response = requests.get(
            USERS_URL,
            headers={"Authorization": f"Bearer {access_token}", "Client-Id": CLIENT_ID},
            timeout=15,
        )
    except requests.RequestException:
        return None
    if response.status_code != 200:
        return None
    try:
        data = response.json().get("data") or []
    except (ValueError, AttributeError):
        return None
    if not data:
        return None
    user = data[0]
    return {
        "twitch_id": user.get("id"),
        "twitch_username": user.get("display_name") or user.get("login") or "Unbekannt",
        "profile_image_url": user.get("profile_image_url", ""),
    }
