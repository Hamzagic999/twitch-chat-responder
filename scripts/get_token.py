#!/usr/bin/env python3
"""One-time zero-dependency helper to generate a Twitch OAuth Refresh Token.

Run this ONCE on any machine with a browser, then copy the printed
TWITCH_REFRESH_TOKEN into your cloud host (Railway, Fly.io, Render, VPS, or .env).

Before running:
1. Go to https://dev.twitch.tv/console/apps and register an app.
2. Add Redirect URL: http://localhost:3000/callback
3. Copy your Client ID and Client Secret.
"""

from __future__ import annotations

import http.server
import json
import os
import secrets
import ssl
import sys
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from typing import Optional

REDIRECT_URI = "http://localhost:3000/callback"
SCOPES = "user:read:chat user:write:chat"
AUTHORIZE_URL = "https://id.twitch.tv/oauth2/authorize"
TOKEN_URL = "https://id.twitch.tv/oauth2/token"

_SYSTEM_CA_BUNDLES = (
    "/etc/ssl/cert.pem",  # macOS
    "/etc/ssl/certs/ca-certificates.crt",  # Debian / Ubuntu
    "/etc/pki/tls/certs/ca-bundle.crt",  # Fedora / RHEL
)


def _fallback_ssl_context() -> Optional[ssl.SSLContext]:
    try:
        import certifi  # type: ignore[import-not-found]

        return ssl.create_default_context(cafile=certifi.where())
    except ImportError:
        pass
    for ca_path in _SYSTEM_CA_BUNDLES:
        if os.path.isfile(ca_path):
            return ssl.create_default_context(cafile=ca_path)
    return None


def exchange_code(client_id: str, client_secret: str, code: str) -> dict:
    payload = urllib.parse.urlencode(
        {
            "client_id": client_id,
            "client_secret": client_secret,
            "code": code,
            "grant_type": "authorization_code",
            "redirect_uri": REDIRECT_URI,
        }
    ).encode("utf-8")
    req = urllib.request.Request(
        TOKEN_URL,
        data=payload,
        method="POST",
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.URLError as exc:
        if not isinstance(exc.reason, ssl.SSLCertVerificationError):
            raise
        ctx = _fallback_ssl_context()
        if ctx is None:
            raise
        with urllib.request.urlopen(req, timeout=20, context=ctx) as resp:
            return json.loads(resp.read().decode("utf-8"))


def main() -> int:
    client_id = os.getenv("TWITCH_CLIENT_ID", "").strip() or input("Twitch Client ID: ").strip()
    client_secret = (
        os.getenv("TWITCH_CLIENT_SECRET", "").strip() or input("Twitch Client Secret: ").strip()
    )
    if not client_id or not client_secret:
        print("Error: Client ID and Client Secret are required.", file=sys.stderr)
        return 1

    expected_state = secrets.token_urlsafe(24)
    received: dict[str, Optional[str]] = {"code": None, "error": None}

    class CallbackHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            parsed = urllib.parse.urlparse(self.path)
            if parsed.path != "/callback":
                self.send_response(404)
                self.end_headers()
                return

            params = urllib.parse.parse_qs(parsed.query)
            state = (params.get("state") or [""])[0]
            if state != expected_state:
                received["error"] = "OAuth state mismatch."
                self._respond("Error: OAuth state mismatch. Please retry.")
                return

            if "error" in params:
                desc = (params.get("error_description") or params["error"])[0]
                received["error"] = desc
                self._respond(f"Twitch authorization failed: {desc}")
                return

            code = (params.get("code") or [""])[0]
            if not code:
                received["error"] = "No authorization code returned."
                self._respond("Error: No authorization code returned.")
                return

            received["code"] = code
            self._respond("Success! You can close this browser tab and return to your terminal.")

        def _respond(self, body: str) -> None:
            encoded = f"<html><body style='font-family:sans-serif;padding:2rem;'><h2>{body}</h2></body></html>".encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)

        def log_message(self, format: str, *args) -> None:  # noqa: A002
            return

    auth_params = urllib.parse.urlencode(
        {
            "client_id": client_id,
            "redirect_uri": REDIRECT_URI,
            "response_type": "code",
            "scope": SCOPES,
            "state": expected_state,
            "force_verify": "true",
        }
    )
    auth_url = f"{AUTHORIZE_URL}?{auth_params}"

    server = http.server.HTTPServer(("127.0.0.1", 3000), CallbackHandler)
    print("\nOpening Twitch authorization page in your browser...")
    print(f"If it does not open automatically, visit:\n  {auth_url}\n")
    webbrowser.open(auth_url)

    while received["code"] is None and received["error"] is None:
        server.handle_request()
    server.server_close()

    if received["error"]:
        print(f"Authorization failed: {received['error']}", file=sys.stderr)
        return 1

    try:
        tokens = exchange_code(client_id, client_secret, received["code"] or "")
    except urllib.error.HTTPError as exc:
        details = exc.read().decode("utf-8", errors="replace")
        print(f"Token exchange failed (HTTP {exc.code}): {details}", file=sys.stderr)
        return 1

    print("\n=== Twitch OAuth Credentials (copy to your server / .env) ===")
    print(f"TWITCH_CLIENT_ID={client_id}")
    print(f"TWITCH_CLIENT_SECRET={client_secret}")
    print(f"TWITCH_REFRESH_TOKEN={tokens.get('refresh_token', '')}")
    print("=============================================================\n")
    print("Keep TWITCH_CLIENT_SECRET and TWITCH_REFRESH_TOKEN private.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
