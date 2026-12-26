"""Authentication routes: /api/auth/login, /api/auth/logout, /api/auth/me."""

from __future__ import annotations

from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Request, Response

from flowrelay.api.auth import (
    SESSION_COOKIE_NAME,
    AuthManager,
    SessionPayload,
    extract_client_ip,
    require_auth,
)
from flowrelay.api.deps import AppContext, get_ctx
from flowrelay.api.schemas import AuthResponse, LoginRequest
from flowrelay.config.settings import IST_TIMEZONE

router = APIRouter(prefix="/api/auth", tags=["auth"])


def _ist_now_str() -> str:
    return datetime.now(timezone.utc).astimezone(IST_TIMEZONE).isoformat()


@router.post("/login", response_model=AuthResponse)
async def login(
    body: LoginRequest,
    request: Request,
    response: Response,
    ctx: AppContext = Depends(get_ctx),
) -> AuthResponse:
    auth: AuthManager = ctx.auth_manager  # type: ignore[assignment]
    if not auth.is_configured:
        raise HTTPException(
            status_code=503,
            detail=(
                "Studio UI password not configured in .env. "
                "Run: python -m flowrelay.scripts.set_ui_password"
            ),
        )

    client_ip = extract_client_ip(request)
    blocked_sec = auth.rate_limiter.check_blocked(client_ip)
    if blocked_sec is not None:
        raise HTTPException(
            status_code=429,
            detail="Too many failed login attempts. Try again later.",
            headers={"Retry-After": str(blocked_sec)},
        )

    if not auth.verify_password(body.password):
        auth.rate_limiter.record_failure(client_ip)
        raise HTTPException(status_code=401, detail="Invalid password.")

    auth.rate_limiter.clear(client_ip)
    token, payload = auth.create_session_token()
    auth.set_session_cookie(response, request, token)
    return AuthResponse(
        authenticated=True,
        expires_at=payload.expires_at_iso,
        ist_now=_ist_now_str(),
    )


@router.post("/logout", response_model=AuthResponse)
async def logout(
    request: Request,
    response: Response,
    ctx: AppContext = Depends(get_ctx),
) -> AuthResponse:
    auth: AuthManager = ctx.auth_manager  # type: ignore[assignment]
    if request.cookies.get(SESSION_COOKIE_NAME):
        auth.clear_session_cookie(response, request)
    else:
        auth.clear_session_cookie(response, request)
    return AuthResponse(authenticated=False, expires_at=None, ist_now=_ist_now_str())


@router.get("/me", response_model=AuthResponse)
async def me(session: SessionPayload = Depends(require_auth)) -> AuthResponse:
    return AuthResponse(
        authenticated=True,
        expires_at=session.expires_at_iso,
        ist_now=_ist_now_str(),
    )
