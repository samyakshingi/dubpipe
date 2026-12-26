"""Scrypt auth, HMAC-SHA256 signed cookies, IP rate limiter, and CSRF guard."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
import time
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from fastapi import HTTPException, Request, Response

from flowrelay.config.settings import Settings
from flowrelay.scripts.set_ui_password import hash_password
from flowrelay.utils.logging_setup import setup_logger

logger = setup_logger("StudioAuth")

SESSION_COOKIE_NAME = "studio_session"
CSRF_HEADER_NAME = "x-requested-with"
CSRF_HEADER_VALUE = "FlowRelayStudio"


def _b64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64url_decode(raw: str) -> bytes:
    padding = "=" * (-len(raw) % 4)
    return base64.urlsafe_b64decode((raw + padding).encode("ascii"))


def verify_scrypt_password(password: str, stored_hash: str) -> bool:
    """Verify `password` against `scrypt$n$r$p$salt_b64$hash_b64` in constant time."""
    if not password or not stored_hash:
        return False
    parts = stored_hash.strip().split("$")
    if len(parts) != 6 or parts[0] != "scrypt":
        return False
    try:
        n_val, r_val, p_val = int(parts[1]), int(parts[2]), int(parts[3])
        salt = base64.urlsafe_b64decode(parts[4].encode("ascii"))
        expected_dk = base64.urlsafe_b64decode(parts[5].encode("ascii"))
        actual_dk = hashlib.scrypt(
            password.encode("utf-8"),
            salt=salt,
            n=n_val,
            r=r_val,
            p=p_val,
            dklen=len(expected_dk),
        )
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(actual_dk, expected_dk)


def extract_client_ip(request: Request) -> str:
    """Return proxy-forwarded client IP if present on loopback peers, else direct peer IP."""
    peer_host = request.client.host if request.client is not None and request.client.host else ""
    cf_ip = (request.headers.get("cf-connecting-ip") or "").strip()
    if cf_ip:
        return cf_ip
    if peer_host in {"127.0.0.1", "::1"}:
        xff = (request.headers.get("x-forwarded-for") or "").strip()
        if xff:
            first_ip = xff.split(",")[0].strip()
            if first_ip:
                return first_ip
    return peer_host or "unknown"


class LoginRateLimiter:
    """Sliding-window per-IP login failure throttle (5 fails / 15 min -> HTTP 429)."""

    def __init__(self, max_attempts: int = 5, window_sec: int = 900) -> None:
        self.max_attempts = max(1, int(max_attempts))
        self.window_sec = max(1, int(window_sec))
        self._failures: dict[str, deque[float]] = {}

    def _prune(self, ip: str, now: float) -> deque[float]:
        q = self._failures.setdefault(ip, deque())
        cutoff = now - self.window_sec
        while q and q[0] <= cutoff:
            q.popleft()
        return q

    def check_blocked(self, ip: str, *, now: float | None = None) -> int | None:
        """Return Retry-After seconds if `ip` is blocked, else None."""
        ts = time.monotonic() if now is None else now
        q = self._prune(ip, ts)
        if len(q) >= self.max_attempts:
            retry_after = max(1, int(round((q[0] + self.window_sec) - ts)))
            return retry_after
        return None

    def record_failure(self, ip: str, *, now: float | None = None) -> None:
        ts = time.monotonic() if now is None else now
        q = self._prune(ip, ts)
        q.append(ts)

    def clear(self, ip: str) -> None:
        self._failures.pop(ip, None)


@dataclass
class SessionPayload:
    sub: str
    iat: int
    exp: int
    nonce: str

    @property
    def expires_at_iso(self) -> str:
        return datetime.fromtimestamp(self.exp, tz=timezone.utc).isoformat()


class AuthManager:
    """Holds scrypt verifier, HMAC session secret, rate limiter, and cookie helpers."""

    def __init__(
        self,
        *,
        password_hash: str = "",
        session_secret: str = "",
        session_days: int = 7,
        cookie_secure: str = "auto",
        allowed_origins: tuple[str, ...] = (),
        rate_limiter: LoginRateLimiter | None = None,
    ) -> None:
        self.password_hash = password_hash.strip()
        if session_secret.strip():
            self.session_secret = session_secret.strip()
        else:
            self.session_secret = secrets.token_urlsafe(32)
            logger.warning(
                "STUDIO_UI_SESSION_SECRET not set; using ephemeral secret "
                "(active browser sessions will reset on restart)."
            )
        self.session_days = max(1, int(session_days))
        self.cookie_secure = cookie_secure.strip().lower() or "auto"
        self.allowed_origins = frozenset(o.rstrip("/").lower() for o in allowed_origins if o.strip())
        self.rate_limiter = rate_limiter or LoginRateLimiter()

    @classmethod
    def from_settings(cls, cfg: Settings) -> AuthManager:
        pw_hash = (cfg.STUDIO_UI_PASSWORD_HASH or "").strip()
        if not pw_hash and (cfg.STUDIO_UI_PASSWORD or "").strip():
            pw_hash = hash_password(cfg.STUDIO_UI_PASSWORD.strip())
            logger.warning(
                "Using plaintext STUDIO_UI_PASSWORD fallback (hashed in memory). "
                "Please switch to STUDIO_UI_PASSWORD_HASH via: "
                "flowrelay/venv/Scripts/python.exe -m flowrelay.scripts.set_ui_password"
            )
        return cls(
            password_hash=pw_hash,
            session_secret=cfg.STUDIO_UI_SESSION_SECRET,
            session_days=cfg.STUDIO_UI_SESSION_DAYS,
            cookie_secure=cfg.STUDIO_UI_COOKIE_SECURE,
            allowed_origins=cfg.STUDIO_UI_ALLOWED_ORIGINS,
        )

    @property
    def is_configured(self) -> bool:
        return bool(self.password_hash)

    def verify_password(self, password: str) -> bool:
        return verify_scrypt_password(password, self.password_hash)

    def _sign(self, payload_b64: str) -> str:
        sig = hmac.new(
            self.session_secret.encode("utf-8"),
            payload_b64.encode("ascii"),
            hashlib.sha256,
        ).digest()
        return _b64url_encode(sig)

    def create_session_token(self, *, now_ts: int | None = None) -> tuple[str, SessionPayload]:
        now = int(time.time()) if now_ts is None else int(now_ts)
        payload = SessionPayload(
            sub="admin",
            iat=now,
            exp=now + self.session_days * 86400,
            nonce=secrets.token_hex(4),
        )
        raw = json.dumps(
            {
                "sub": payload.sub,
                "iat": payload.iat,
                "exp": payload.exp,
                "nonce": payload.nonce,
            },
            separators=(",", ":"),
        ).encode("utf-8")
        payload_b64 = _b64url_encode(raw)
        token = f"{payload_b64}.{self._sign(payload_b64)}"
        return token, payload

    def verify_session_token(self, token: str | None, *, now_ts: int | None = None) -> SessionPayload | None:
        if not token or "." not in token:
            return None
        parts = token.split(".")
        if len(parts) != 2:
            return None
        payload_b64, sig_b64 = parts
        expected_sig = self._sign(payload_b64)
        if not hmac.compare_digest(sig_b64, expected_sig):
            return None
        try:
            data: dict[str, Any] = json.loads(_b64url_decode(payload_b64).decode("utf-8"))
            sub = str(data["sub"])
            iat = int(data["iat"])
            exp = int(data["exp"])
            nonce = str(data["nonce"])
        except (ValueError, KeyError, TypeError):
            return None
        now = int(time.time()) if now_ts is None else int(now_ts)
        if now >= exp or sub != "admin":
            return None
        return SessionPayload(sub=sub, iat=iat, exp=exp, nonce=nonce)

    def is_cookie_secure(self, request: Request) -> bool:
        if self.cookie_secure == "true":
            return True
        if self.cookie_secure == "false":
            return False
        fwd_proto = (request.headers.get("x-forwarded-proto") or "").split(",")[0].strip().lower()
        return fwd_proto == "https" or request.url.scheme == "https"

    def set_session_cookie(self, response: Response, request: Request, token: str) -> None:
        response.set_cookie(
            key=SESSION_COOKIE_NAME,
            value=token,
            max_age=self.session_days * 86400,
            httponly=True,
            samesite="lax",
            path="/",
            secure=self.is_cookie_secure(request),
        )

    def clear_session_cookie(self, response: Response, request: Request) -> None:
        response.delete_cookie(
            key=SESSION_COOKIE_NAME,
            path="/",
            httponly=True,
            samesite="lax",
            secure=self.is_cookie_secure(request),
        )

    def check_csrf(self, request: Request) -> None:
        """Require `X-Requested-With: FlowRelayStudio` OR an allowed `Origin` header."""
        header_val = (request.headers.get(CSRF_HEADER_NAME) or "").strip()
        if header_val == CSRF_HEADER_VALUE:
            return
        origin = (request.headers.get("origin") or "").strip().rstrip("/").lower()
        if origin and origin in self.allowed_origins:
            return
        raise HTTPException(
            status_code=403,
            detail="CSRF validation failed (missing X-Requested-With header or allowed Origin).",
        )


def require_auth(request: Request) -> SessionPayload:
    """FastAPI dependency rejecting missing/expired/tampered session cookies with 401."""
    auth: AuthManager = request.app.state.ctx.auth_manager
    token = request.cookies.get(SESSION_COOKIE_NAME)
    payload = auth.verify_session_token(token)
    if payload is None:
        raise HTTPException(status_code=401, detail="Authentication required.")
    return payload


def require_csrf(request: Request) -> None:
    """FastAPI dependency enforcing CSRF checks on mutating API routes."""
    if request.method in {"POST", "PUT", "PATCH", "DELETE"}:
        auth: AuthManager = request.app.state.ctx.auth_manager
        auth.check_csrf(request)
