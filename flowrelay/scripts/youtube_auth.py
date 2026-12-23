"""One-time local loopback OAuth 2.0 helper to mint a YouTube Data API v3 refresh token."""

from __future__ import annotations

import secrets
import sys
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import parse_qs, urlencode, urlparse

import httpx

from flowrelay.config.settings import settings

AUTH_ENDPOINT = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_ENDPOINT = "https://oauth2.googleapis.com/token"
SCOPES = " ".join(
    (
        "https://www.googleapis.com/auth/youtube.upload",
        "https://www.googleapis.com/auth/youtube.readonly",
    )
)


def _run_oauth_flow() -> int:
    client_id = settings.YOUTUBE_CLIENT_ID.strip()
    client_secret = settings.YOUTUBE_CLIENT_SECRET.strip()
    if not client_id or not client_secret:
        print(
            "ERROR: Set YOUTUBE_CLIENT_ID and YOUTUBE_CLIENT_SECRET in root .env first.",
            file=sys.stderr,
        )
        return 2

    expected_state = secrets.token_urlsafe(16)
    result: dict[str, str] = {}

    class _CallbackHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            parsed = urlparse(self.path)
            if parsed.path != "/callback":
                self.send_error(404, "Not found")
                return
            qs = parse_qs(parsed.query)
            if "error" in qs:
                result["error"] = qs["error"][0]
                body = b"OAuth authorization declined or failed. You may close this tab."
                self.send_response(400)
            elif qs.get("state", [""])[0] != expected_state:
                result["error"] = "OAuth state mismatch."
                body = b"State verification failed. Please retry youtube_auth."
                self.send_response(400)
            elif "code" in qs:
                result["code"] = qs["code"][0]
                body = b"Authorization complete! Return to your terminal."
                self.send_response(200)
            else:
                result["error"] = "Missing authorization code."
                body = b"Missing authorization code."
                self.send_response(400)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: object) -> None:
            del format, args

    server = HTTPServer(("127.0.0.1", 0), _CallbackHandler)
    server.timeout = 300
    port = server.server_address[1]
    redirect_uri = f"http://127.0.0.1:{port}/callback"

    auth_url = f"{AUTH_ENDPOINT}?" + urlencode(
        {
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "response_type": "code",
            "scope": SCOPES,
            "access_type": "offline",
            "prompt": "consent",
            "state": expected_state,
        }
    )

    print("Opening Google OAuth consent screen in your browser...")
    print(f"If the browser does not open, visit:\n{auth_url}\n")
    webbrowser.open(auth_url)

    try:
        deadline = time.monotonic() + 300.0
        while "code" not in result and "error" not in result:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            server.timeout = min(remaining, 30.0)
            server.handle_request()
    finally:
        server.server_close()

    if "error" in result:
        print(f"ERROR: OAuth callback failed: {result['error']}", file=sys.stderr)
        return 1

    code = result.get("code", "")
    if not code:
        print("ERROR: Timed out waiting for OAuth callback.", file=sys.stderr)
        return 1

    res = httpx.post(
        TOKEN_ENDPOINT,
        data={
            "code": code,
            "client_id": client_id,
            "client_secret": client_secret,
            "redirect_uri": redirect_uri,
            "grant_type": "authorization_code",
        },
        timeout=30.0,
    )
    if res.status_code != 200:
        safe_body = res.text.replace(client_secret, "<REDACTED>")[:400]
        print(f"ERROR: Token exchange failed (HTTP {res.status_code}): {safe_body}", file=sys.stderr)
        return 1

    payload = res.json()
    refresh_token = str(payload.get("refresh_token") or "").strip()
    if not refresh_token:
        print(
            "ERROR: Google did not return a refresh_token. Revoke previous app access at "
            "https://myaccount.google.com/permissions and re-run.",
            file=sys.stderr,
        )
        return 1

    print("\nSuccess! Add this line to your root .env file (DO NOT commit it):\n")
    print(f"YOUTUBE_REFRESH_TOKEN={refresh_token}")
    print("\nAlso ensure YOUTUBE_ENABLED=true in root .env.")
    print(
        "Tip: Publish your Google Cloud OAuth consent screen ('In Production') so "
        "Google does not expire refresh tokens every 7 days."
    )
    return 0


def main() -> None:
    raise SystemExit(_run_oauth_flow())


if __name__ == "__main__":
    main()
