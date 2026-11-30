"""
Spotify track search (clean results only).

Auth: Client Credentials flow. This is appropriate here — and only here —
because track search is public catalog data, not anything user-specific.
See Spotify_Specs/specs.md before extending this to anything that touches
a user's library, playlists, or playback (that requires Authorization
Code with PKCE instead).

Requires SPOTIFY_CLIENT_ID and SPOTIFY_CLIENT_SECRET as environment
variables. Never hardcode the client secret in source.
"""

import base64
import os
import time

import requests

TOKEN_URL = "https://accounts.spotify.com/api/token"
SEARCH_URL = "https://api.spotify.com/v1/search"

PAGE_SIZE = 50
MAX_PAGES = 3
MAX_RATE_LIMIT_RETRIES = 3


def _get_access_token() -> str:
    client_id = os.environ["SPOTIFY_CLIENT_ID"]
    client_secret = os.environ["SPOTIFY_CLIENT_SECRET"]
    credentials = base64.b64encode(f"{client_id}:{client_secret}".encode()).decode()

    response = requests.post(
        TOKEN_URL,
        headers={"Authorization": f"Basic {credentials}"},
        data={"grant_type": "client_credentials"},
        timeout=10,
    )
    response.raise_for_status()
    return response.json()["access_token"]


def _search_page(query: str, access_token: str, offset: int) -> requests.Response:
    headers = {"Authorization": f"Bearer {access_token}"}
    params = {"q": query, "type": "track", "limit": PAGE_SIZE, "offset": offset}

    for attempt in range(MAX_RATE_LIMIT_RETRIES):
        response = requests.get(SEARCH_URL, headers=headers, params=params, timeout=10)
        if response.status_code != 429:
            return response
        retry_after = int(response.headers.get("Retry-After", 2 ** attempt))
        time.sleep(retry_after)

    # One last attempt; let the caller's raise_for_status surface the failure.
    return requests.get(SEARCH_URL, headers=headers, params=params, timeout=10)


def search_clean_tracks(query: str, limit: int = 5) -> list[dict]:
    """
    Search Spotify for tracks matching `query` and return up to `limit`
    non-explicit results.

    Returns a list of dicts: {"track": str, "artists": [str, ...]}.
    Raises RuntimeError with Spotify's own error message on failure.
    """
    access_token = _get_access_token()
    clean_tracks: list[dict] = []

    for page in range(MAX_PAGES):
        if len(clean_tracks) >= limit:
            break

        response = _search_page(query, access_token, offset=page * PAGE_SIZE)

        if response.status_code == 401:
            # Token expired mid-run (unlikely this quickly, but handle it).
            access_token = _get_access_token()
            response = _search_page(query, access_token, offset=page * PAGE_SIZE)

        try:
            response.raise_for_status()
        except requests.HTTPError as exc:
            detail = response.json().get("error", {}).get("message", str(exc))
            raise RuntimeError(f"Spotify search failed: {detail}") from exc

        items = response.json()["tracks"]["items"]
        if not items:
            break  # no more results to page through

        for track in items:
            if not track["explicit"]:
                clean_tracks.append(
                    {
                        "track": track["name"],
                        "artists": [artist["name"] for artist in track["artists"]],
                    }
                )

    return clean_tracks[:limit]


if __name__ == "__main__":
    for result in search_clean_tracks("sunflower"):
        print(f"{result['track']} — {', '.join(result['artists'])}")
