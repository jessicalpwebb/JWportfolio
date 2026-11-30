"""
Fetch the authenticated user's top clean (non-explicit) tracks from Spotify.

Auth: Authorization Code with PKCE. This is user-specific data (your own
top tracks, via the `user-top-read` scope) — Client Credentials has no
user context and cannot call /me/* endpoints at all, so PKCE is required
here, not just preferred. See Spotify_Specs/specs.md.

Run this locally. It opens your browser once for a one-time Spotify
login/consent, then prints JSON to stdout. No client secret is needed
(that's the point of PKCE) — only SPOTIFY_CLIENT_ID as an environment
variable.

Before running: in your Spotify Developer Dashboard, add
"http://127.0.0.1:8080/callback" as a Redirect URI on your app
(Settings > Redirect URIs). Must be this exact value — Spotify requires
http://127.0.0.1, not http://localhost, for local development.
"""

import base64
import hashlib
import html
import json
import os
import re
import secrets
import socketserver
import time
import webbrowser
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlparse

import requests
from dotenv import load_dotenv

load_dotenv()

AUTH_URL = "https://accounts.spotify.com/authorize"
TOKEN_URL = "https://accounts.spotify.com/api/token"
TOP_TRACKS_URL = "https://api.spotify.com/v1/me/top/tracks"

REDIRECT_PORT = 8080
REDIRECT_URI = f"http://127.0.0.1:{REDIRECT_PORT}/callback"
SCOPE = "user-top-read"  # minimum scope needed for this one feature
PAGE_SIZE = 50
MAX_RATE_LIMIT_RETRIES = 3

# scripts/spotify_top_tracks.py -> repo root -> HTML/about.html
ABOUT_HTML_PATH = Path(__file__).resolve().parent.parent / "HTML" / "about.html"
MARKER_START = "<!-- SPOTIFY_TRACKS:START"
MARKER_END = "<!-- SPOTIFY_TRACKS:END -->"


def _generate_pkce_pair() -> tuple[str, str]:
    verifier = base64.urlsafe_b64encode(secrets.token_bytes(64)).decode().rstrip("=")
    challenge = base64.urlsafe_b64encode(
        hashlib.sha256(verifier.encode()).digest()
    ).decode().rstrip("=")
    return verifier, challenge


def _get_authorization_code(client_id: str, code_challenge: str, state: str) -> str:
    """Open the browser for login/consent; a local server catches the redirect."""
    auth_params = {
        "client_id": client_id,
        "response_type": "code",
        "redirect_uri": REDIRECT_URI,
        "code_challenge_method": "S256",
        "code_challenge": code_challenge,
        "scope": SCOPE,
        "state": state,
    }
    webbrowser.open(f"{AUTH_URL}?{urlencode(auth_params)}")

    captured: dict = {}

    class CallbackHandler(BaseHTTPRequestHandler):
        def do_GET(self):
            query = parse_qs(urlparse(self.path).query)
            captured["code"] = query.get("code", [None])[0]
            captured["state"] = query.get("state", [None])[0]
            captured["error"] = query.get("error", [None])[0]
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(
                b"<html><body>Done! You can close this tab and return to the terminal.</body></html>"
            )

        def log_message(self, *args):
            pass  # keep stdout clean for the JSON we print later

    with socketserver.TCPServer(("127.0.0.1", REDIRECT_PORT), CallbackHandler) as httpd:
        httpd.handle_request()  # blocks until the one redirect comes in

    if captured.get("error"):
        raise RuntimeError(f"Spotify authorization denied: {captured['error']}")
    if captured.get("state") != state:
        raise RuntimeError("State mismatch on redirect — possible CSRF, aborting.")
    if not captured.get("code"):
        raise RuntimeError("No authorization code received.")

    return captured["code"]


def _exchange_code_for_token(client_id: str, code: str, verifier: str) -> str:
    response = requests.post(
        TOKEN_URL,
        data={
            "client_id": client_id,
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": REDIRECT_URI,
            "code_verifier": verifier,
        },
        timeout=10,
    )
    response.raise_for_status()
    return response.json()["access_token"]


def _authenticate() -> str:
    client_id = os.environ["SPOTIFY_CLIENT_ID"]
    verifier, challenge = _generate_pkce_pair()
    state = secrets.token_urlsafe(16)
    code = _get_authorization_code(client_id, challenge, state)
    return _exchange_code_for_token(client_id, code, verifier)


def get_top_clean_tracks(limit: int = 5, time_range: str = "short_term") -> list[dict]:
    """
    Return up to `limit` of the logged-in user's top tracks that are not
    marked explicit, as [{"track", "artists", "spotify_id", "spotify_url"}, ...].
    spotify_id/spotify_url are public identifiers from the track object —
    useful for an "Open in Spotify" link or Spotify's official embed widget
    (https://open.spotify.com/embed/track/{spotify_id}), not sensitive data.

    time_range: Spotify's own windows — "short_term" (~4 weeks),
    "medium_term" (~6 months, default), or "long_term" (~1+ years).
    """
    access_token = _authenticate()
    headers = {"Authorization": f"Bearer {access_token}"}
    clean_tracks: list[dict] = []
    offset = 0

    while len(clean_tracks) < limit:
        params = {"time_range": time_range, "limit": PAGE_SIZE, "offset": offset}
        response = None

        for attempt in range(MAX_RATE_LIMIT_RETRIES):
            response = requests.get(TOP_TRACKS_URL, headers=headers, params=params, timeout=10)
            if response.status_code != 429:
                break
            retry_after = int(response.headers.get("Retry-After", 2 ** attempt))
            time.sleep(retry_after)

        try:
            response.raise_for_status()
        except requests.HTTPError as exc:
            detail = response.json().get("error", {}).get("message", str(exc))
            raise RuntimeError(f"Fetching top tracks failed: {detail}") from exc

        items = response.json()["items"]
        if not items:
            break  # no more pages

        for track in items:
            if not track["explicit"]:
                clean_tracks.append(
                    {
                        "track": track["name"],
                        "artists": [artist["name"] for artist in track["artists"]],
                        "spotify_id": track["id"],
                        "spotify_url": track["external_urls"]["spotify"],
                    }
                )

        offset += PAGE_SIZE

    return clean_tracks[:limit]


def _render_track_item(track: dict, indent: str = "                ") -> str:
    """Render one track as the same <li> markup used in about.html."""
    name = html.escape(track["track"])
    artists = html.escape(", ".join(track["artists"]))
    track_id = track["spotify_id"]
    url = html.escape(track["spotify_url"])
    embed_src = f"https://open.spotify.com/embed/track/{track_id}?utm_source=generator&theme=0"

    return (
        f'{indent}<li class="top-track-item">\n'
        f'{indent}    <iframe class="spotify-embed" src="{embed_src}" width="100%" height="80" '
        f'frameborder="0" allow="autoplay; clipboard-write; encrypted-media; fullscreen; picture-in-picture" '
        f'loading="lazy" title="{name} by {artists} on Spotify"></iframe>\n'
        f'{indent}    <a href="{url}" target="_blank" rel="noopener" class="spotify-link">\n'
        f'{indent}        <span class="material-symbols-outlined icon-inline">open_in_new</span> Open in Spotify\n'
        f'{indent}    </a>\n'
        f'{indent}</li>'
    )


def update_about_page(tracks: list[dict]) -> None:
    """
    Regenerate the Music section's track list in HTML/about.html in place,
    replacing everything between the SPOTIFY_TRACKS:START/END marker
    comments. Leaves the rest of the file untouched.
    """
    page_html = ABOUT_HTML_PATH.read_text(encoding="utf-8")

    pattern = re.compile(
        re.escape(MARKER_START) + r".*?" + re.escape(MARKER_END),
        re.DOTALL,
    )
    if not pattern.search(page_html):
        raise RuntimeError(
            f"Couldn't find {MARKER_START!r} / {MARKER_END!r} markers in "
            f"{ABOUT_HTML_PATH}. Add them around the <ul class=\"top-tracks-list\"> "
            "block's <li> items to enable auto-update."
        )

    rendered_items = "\n".join(_render_track_item(t) for t in tracks)
    replacement = (
        f"{MARKER_START} — auto-generated by scripts/spotify_top_tracks.py, "
        f"do not hand-edit between these markers -->\n"
        f"{rendered_items}\n"
        f"                {MARKER_END}"
    )

    updated_html = pattern.sub(lambda _: replacement, page_html, count=1)
    ABOUT_HTML_PATH.write_text(updated_html, encoding="utf-8")


if __name__ == "__main__":
    top_tracks = get_top_clean_tracks()
    print(json.dumps(top_tracks, indent=2))
    update_about_page(top_tracks)
    print(f"\nUpdated {ABOUT_HTML_PATH}")
