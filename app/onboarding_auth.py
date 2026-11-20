"""Server-side Cognito managed login for the setup portal."""

import base64
import hashlib
import hmac
import json
import os
import re
import time
from dataclasses import dataclass, field
from urllib.parse import urlencode, urlsplit
from uuid import UUID

import httpx

from app.onboarding_store import create_token, hash_token, normalize_email

PORTAL_PATH = "/client-setup"
QUESTIONNAIRE_PATH = "/onboarding"
FLOW_SECONDS = 600


class SetupConfigurationError(Exception):
    pass


class AuthenticationRejected(Exception):
    pass


class EmailVerificationRequired(Exception):
    pass


class ProviderUnavailable(Exception):
    pass


def origin(value, *, allow_loopback=False):
    try:
        url = urlsplit(value)
        port = url.port
        allowed_scheme = url.scheme == "https" or (
            allow_loopback and url.scheme == "http" and url.hostname in {"localhost", "127.0.0.1"}
        )
        if (
            allowed_scheme and url.hostname and url.username is None and url.password is None
            and url.path in {"", "/"} and not url.query and not url.fragment
            and not any(char.isspace() for char in value) and "\\" not in value
            and re.fullmatch(r"[a-z0-9][a-z0-9.-]*[a-z0-9]", url.hostname)
        ):
            host = url.hostname
            default_port = 443 if url.scheme == "https" else 80
            authority = host if port is None or port == default_port else f"{host}:{port}"
            return f"{url.scheme}://{authority}"
    except ValueError:
        pass
    raise SetupConfigurationError


@dataclass(frozen=True)
class Settings:
    portal_origin: str
    cognito_origin: str
    pool_id: str
    client_id: str
    client_secret: str = field(repr=False)
    cookie_key: bytes = field(repr=False)
    database_url: str = field(repr=False)
    questionnaire_enabled: bool = False
    reviewer_emails: frozenset[str] = frozenset()

    @property
    def callback_url(self):
        return self.portal_origin + PORTAL_PATH + "/callback"

    @property
    def secure_cookies(self):
        return self.portal_origin.startswith("https://")

    @property
    def landing_path(self):
        return QUESTIONNAIRE_PATH if self.questionnaire_enabled else PORTAL_PATH


def settings():
    if os.getenv("ONBOARDING_ENABLED", "").lower() != "true":
        return None
    portal_origin = origin(os.getenv("ONBOARDING_ORIGIN", ""), allow_loopback=True)
    cognito_origin = origin(os.getenv("ONBOARDING_COGNITO_ORIGIN", ""))
    pool_id = os.getenv("ONBOARDING_COGNITO_POOL_ID", "")
    client_id = os.getenv("ONBOARDING_COGNITO_CLIENT_ID", "")
    client_secret = os.getenv("ONBOARDING_COGNITO_CLIENT_SECRET", "")
    cookie_key = os.getenv("ONBOARDING_COOKIE_SECRET", "").encode()
    database_url = os.getenv("DATABASE_URL", "").strip()
    if (
        not re.fullmatch(r"[a-z0-9-]+_[A-Za-z0-9]+", pool_id)
        or not re.fullmatch(r"[A-Za-z0-9]{1,128}", client_id)
        or not client_secret or len(cookie_key) < 32 or not database_url
    ):
        raise SetupConfigurationError
    reviewer_emails = frozenset()
    if os.getenv("ONBOARDING_REVIEW_ENABLED") == "true":
        reviewer_emails = frozenset(filter(None, map(normalize_email, os.getenv("ONBOARDING_REVIEWER_EMAILS", "").split(","))))
    return Settings(portal_origin, cognito_origin, pool_id, client_id, client_secret,
                    cookie_key, database_url, os.getenv("ONBOARDING_QUESTIONNAIRE_ENABLED") == "true", reviewer_emails)


def _base64url(raw):
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _signature(key, value):
    return _base64url(hmac.digest(key, value.encode("ascii"), hashlib.sha256))


def begin_login(config, invite_hash=None, *, reviewer=False):
    state, verifier = create_token(), create_token()
    payload = _base64url(json.dumps({
        "state": state, "verifier": verifier, "invite": invite_hash, "reviewer": reviewer,
        "expires_at": int(time.time()) + FLOW_SECONDS,
    }).encode())
    cookie = f"{payload}.{_signature(config.cookie_key, payload)}"
    query = urlencode({
        "client_id": config.client_id,
        "redirect_uri": config.callback_url,
        "response_type": "code",
        "scope": "openid email",
        "code_challenge_method": "S256",
        "code_challenge": _base64url(hashlib.sha256(verifier.encode("ascii")).digest()),
        "state": state,
        "prompt": "login",
    })
    return config.cognito_origin + "/oauth2/authorize?" + query, cookie


def read_flow(config, cookie, state):
    if hash_token(state) is None or not cookie or len(cookie) > 1024 or not cookie.isascii():
        raise AuthenticationRejected
    payload, _, signature = cookie.partition(".")
    if not hmac.compare_digest(signature, _signature(config.cookie_key, payload)):
        raise AuthenticationRejected
    flow = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
    if not hmac.compare_digest(state, flow["state"]) or flow["expires_at"] <= time.time():
        raise AuthenticationRejected
    return flow


def verified_identity(config, code, verifier):
    """Obtain identity from Cognito over TLS using a server-redeemed access token.

    The OAuth code is bound to this client and PKCE flow. Cognito validates the
    access token at userInfo. No JWT from the browser is accepted or decoded.
    """
    try:
        with httpx.Client(timeout=5, trust_env=False) as client:
            response = client.post(
                config.cognito_origin + "/oauth2/token",
                auth=(config.client_id, config.client_secret),
                data={"grant_type": "authorization_code", "code": code,
                      "redirect_uri": config.callback_url, "code_verifier": verifier},
            )
            if response.status_code in {400, 401}:
                raise AuthenticationRejected
            response.raise_for_status()
            access_token = response.json()["access_token"]
            if not isinstance(access_token, str) or not access_token:
                raise ProviderUnavailable
            response = client.get(
                config.cognito_origin + "/oauth2/userInfo",
                headers={"Authorization": f"Bearer {access_token}"},
            )
            response.raise_for_status()
            profile = response.json()
        subject = UUID(profile["sub"])
        email = normalize_email(profile.get("email"))
    except (httpx.HTTPError, KeyError, AttributeError, TypeError, ValueError):
        raise ProviderUnavailable from None

    verified = profile.get("email_verified")
    if not email or (verified is not True and verified != "true"):
        raise EmailVerificationRequired
    return f"{config.pool_id}:{subject}", email
