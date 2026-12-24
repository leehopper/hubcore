from __future__ import annotations

from io import BytesIO
from urllib.parse import parse_qs, urlsplit

import pytest
from google.auth.credentials import AnonymousCredentials
from google.auth.transport.requests import AuthorizedSession
from requests import Response

from hubhost.google import GoogleHTTPError, get_bytes, iter_items


def test_forbidden_google_reads_keep_the_original_error(monkeypatch: pytest.MonkeyPatch) -> None:
    response = Response()
    response.status_code = 403
    response.raw = BytesIO(b'{"error":{"errors":[{"reason":"cannotDownloadFile"}]}}')
    replies = iter([response])
    with AuthorizedSession(AnonymousCredentials()) as session:
        monkeypatch.setattr(session, "get", lambda *_a, **_kw: next(replies))
        with pytest.raises(GoogleHTTPError) as failure:
            get_bytes("https://www.googleapis.com/drive/v3/files/abc?alt=media", session)
    assert (failure.value.code, failure.value.reason) == (403, "cannotDownloadFile")
    assert "alt=media" not in str(failure.value)


def test_google_page_tokens_are_encoded_and_a_repeated_token_stops_the_read() -> None:
    def get(url: str) -> dict:
        query = parse_qs(urlsplit(url).query)
        if "pageToken" not in query:
            return {"rows": [{"id": "first"}], "nextPageToken": "page+two"}
        assert query["pageToken"] == ["page+two"]
        return {"rows": [{"id": "second"}], "nextPageToken": "page+two"}

    pages = iter_items(get, "https://www.googleapis.com/example", {"limit": 20}, "rows")
    assert next(pages) == {"id": "first"}
    assert next(pages) == {"id": "second"}
    with pytest.raises(RuntimeError, match="did not advance"):
        next(pages)
