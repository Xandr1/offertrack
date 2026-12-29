"""Small, bounded HTTP boundary. Never include response bodies or credentials in errors."""

from __future__ import annotations

import json
import subprocess
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, Request, build_opener


class Failure(Exception):
    pass


def require(condition, message):
    if not condition:
        raise Failure(message)


class ApiFailure(Failure):
    def __init__(self, status: int):
        self.status = status
        super().__init__(f"API request failed (HTTP {status}); retry the operation after checking access/status")


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class Http:
    def __init__(self):
        self.opener = build_opener(NoRedirect())

    def request(self, method, url, *, token=None, body=None, headers=None, json_response=True):
        headers = {"Accept": "application/json", **(headers or {})}
        if url.startswith("https://api.github.com/"):
            headers.update({"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"})
        if token:
            headers["Authorization"] = "Bearer " + token
        data = None
        if body is not None:
            data = json.dumps(body, separators=(",", ":")).encode()
            headers["Content-Type"] = "application/json"
        request = Request(url, data=data, headers=headers, method=method)
        try:
            with self.opener.open(request, timeout=30) as response:
                raw = response.read(2_000_001)
        except HTTPError as error:
            # HTTPError owns the response stream. Python 3.14 can include the
            # raw server reason in a ResourceWarning if left to the collector.
            error.close()
            raise ApiFailure(error.code) from None
        except (URLError, TimeoutError, OSError):
            raise Failure("API connection failed or timed out; outcome may be unknown, rerun to reconcile") from None
        if len(raw) > 2_000_000:
            raise Failure("API response exceeded the size limit")
        if not json_response:
            return response.status
        try:
            result = json.loads(raw)
        except (ValueError, UnicodeError):
            raise Failure("API returned malformed JSON") from None
        if not isinstance(result, dict):
            raise Failure("API returned an invalid object")
        return result

    def health(self, url, headers, expected):
        try:
            result = self.request("GET", url, headers=headers, json_response=expected is not None)
        except ApiFailure as error:
            if error.status in {429, 500, 502, 503, 504}:
                return False
            raise
        return expected is None or result.get("status") == expected


def access_token():
    try:
        result = subprocess.run(
            ["gcloud", "auth", "print-access-token", "--quiet"],
            capture_output=True, text=True, timeout=45, check=True,
        )
    except (subprocess.SubprocessError, OSError):
        raise Failure("WIF access-token acquisition failed; no CLI diagnostics were logged") from None
    token = result.stdout.strip()
    if not token or any(character.isspace() for character in token):
        raise Failure("WIF returned an invalid access token")
    return token
