"""Shared REST paging and authenticated requests for Google collectors."""

from __future__ import annotations

import json
import time
import urllib.parse
from collections.abc import Callable, Iterator, Mapping
from pathlib import Path
from typing import Any, TypeVar

from google.auth.exceptions import GoogleAuthError
from google.auth.transport.requests import AuthorizedSession
from google.oauth2.credentials import Credentials
from requests import Response
from requests.adapters import HTTPAdapter
from requests.exceptions import RequestException
from urllib3.util import Retry

HTTP_TIMEOUT = 15
HTTP_ATTEMPTS = 3
QUOTA_REASONS = frozenset({"rateLimitExceeded", "userRateLimitExceeded"})
USER_AGENT = "hubcore/1.0"
T = TypeVar("T")


def conference_links(event: Mapping[str, Any]) -> list[str]:
    """Preserve conference links for matching calendar invitations."""
    points = (event.get("conferenceData") or {}).get("entryPoints") or []
    links = [event.get("hangoutLink"), *(point.get("uri") for point in points)]
    return list(dict.fromkeys(link for link in links if link))


class GoogleHTTPError(RuntimeError):
    """A Google answer with an HTTP error status; `code` is the status and `reason` Google's own."""

    def __init__(self, code: int, url: str, detail: str) -> None:
        # Google puts its reason after a long message, so it is read before the detail is cut.
        super().__init__(f"HTTP {code} from {url.split('?', maxsplit=1)[0]}: {detail[:600]}")
        self.code = code
        self.reason = _error_reason(detail)


class GoogleCredentialsError(RuntimeError):
    """The authorized session could not refresh its Google credential."""


def _error_reason(detail: str) -> str:
    try:
        errors = json.loads(detail).get("error", {}).get("errors") or [{}]
        return str(errors[0].get("reason") or "")
    except (ValueError, AttributeError, TypeError):
        return ""


def iter_items(get: Callable[[str], dict], url: str, params: Mapping[str, str | int], field: str) -> Iterator[dict]:
    """Yield the requested collection one page at a time, so callers can stop early."""
    query = dict(params)
    seen: set[str] = set()
    while True:
        page = get(f"{url}?{urllib.parse.urlencode(query)}")
        yield from page.get(field) or []
        token = page.get("nextPageToken")
        if not token:
            return
        if token in seen:
            raise RuntimeError(f"the listing at {url} did not advance past a page")
        seen.add(token)
        query["pageToken"] = token


def _quota_delay(error: GoogleHTTPError, retry_after: str, delay: int, minimum: int) -> int | None:
    if error.code != 429 and (error.code != 403 or error.reason not in QUOTA_REASONS):
        return None
    if retry_after.isdecimal():
        delay = min(int(retry_after), 60)
    elif error.code == 429:
        delay = 10
    return max(delay, minimum)


def google_session(credentials_file: Path) -> AuthorizedSession:
    # An empty scope request lets Google use the scopes already granted to the refresh token.
    credentials = Credentials.from_authorized_user_file(credentials_file, scopes=())
    session = AuthorizedSession(credentials)
    retries = Retry(
        total=HTTP_ATTEMPTS - 1,
        allowed_methods={"GET"},
        status_forcelist=range(500, 600),
        backoff_factor=1,
        raise_on_status=False,
        respect_retry_after_header=False,
    )
    session.mount("https://", HTTPAdapter(max_retries=retries))
    return session


def get_bytes(
    url: str,
    session: AuthorizedSession,
    timeout: float = 60,
    *,
    attempts: int = HTTP_ATTEMPTS,
    quota_wait: int = 0,
) -> bytes:
    """Read a response, retrying only Google quota errors above the transport layer."""
    return _get(url, session, timeout, lambda response: response.content, attempts, quota_wait)


def get_download(url: str, session: AuthorizedSession, target: Path, timeout: float = 60) -> Path:
    """Stream an authorized download to its caller's scratch file."""

    def read(response: Response) -> Path:
        with target.open("wb") as stream:
            for chunk in response.iter_content(chunk_size=1024 * 1024):
                stream.write(chunk)
        return target

    return _get(url, session, timeout, read, HTTP_ATTEMPTS, 0)


def _get(
    url: str,
    session: AuthorizedSession,
    timeout: float,
    read: Callable[[Response], T],
    attempts: int,
    quota_wait: int,
) -> T:
    endpoint = url.split("?", maxsplit=1)[0]
    for attempt in range(1, attempts + 1):
        try:
            with session.get(url, headers={"User-Agent": USER_AGENT}, timeout=timeout, stream=True) as response:
                if response.ok:
                    return read(response)
                detail = next(response.iter_content(chunk_size=8000), b"").decode(errors="replace")
                error = GoogleHTTPError(response.status_code, endpoint, detail)
                delay = _quota_delay(error, response.headers.get("Retry-After", ""), min(2**attempt, 8), quota_wait)
        except GoogleAuthError as error:
            # Keep the OAuth response out of the error message.
            raise GoogleCredentialsError(f"Google credential refresh failed: {type(error).__name__}") from None
        except RequestException as error:
            raise RuntimeError(f"network error reaching {endpoint}: {type(error).__name__}") from None
        if attempt == attempts or delay is None:
            raise error
        time.sleep(delay)
    raise RuntimeError(f"no HTTP attempts made for {endpoint}")
