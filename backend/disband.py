"""Small async client for the Disband separation API."""

from __future__ import annotations

import json
import ipaddress
import os
import re
from pathlib import Path
from typing import Any, Literal
from urllib.parse import quote, urljoin, urlsplit

import httpx

API_BASE_URL = "https://api.disband.io/v1"
API_KEY_ENV_NAME = "DISBAND_KEY"
ENV_FILE_PATH = Path(__file__).resolve().with_name(".env")
PREFER_WAIT_SECONDS = 60

REQUEST_TIMEOUT = httpx.Timeout(
    connect=10.0,
    read=75.0,
    write=120.0,
    pool=10.0,
)
MAX_STEM_DOWNLOAD_BYTES = 100 * 1024 * 1024

MAIN_STEMS = (
    "vocals",
    "instrumental.drums",
    "instrumental.bass",
    "instrumental.guitar",
    "instrumental.piano",
    "instrumental.other",
)
MP3_FORMAT = "mp3"
# Disband may add remote statuses. Keep this as ``str`` so clients can retain
# an unfamiliar status without mistaking it for a terminal state.
KnownSeparationStatus = Literal["uploading", "queued", "processing", "ready", "failed"]
SeparationStatus = str
LocalSeparationStatus = Literal["submission_unknown"]
LOCAL_SUBMISSION_UNKNOWN_STATUS = "submission_unknown"
TERMINAL_STATUSES = frozenset({"ready", "failed"})
LEGACY_API_KEY_ENV_NAME = "DISBAND_API_KEY"


class DisbandServiceError(RuntimeError):
    """Base exception for Disband client errors."""


class DisbandConfigurationError(DisbandServiceError):
    """Raised when the Disband API key cannot be loaded."""


class DisbandTimeoutError(DisbandServiceError):
    """Raised when a Disband API request times out."""


class DisbandTransportError(DisbandServiceError):
    """Raised when a Disband API request cannot be completed."""


class DisbandHTTPError(DisbandServiceError):
    """Raised for non-success HTTP responses from Disband."""

    def __init__(
        self,
        status_code: int,
        problem_type: str | None = None,
        request_id: str | None = None,
    ) -> None:
        self.status_code = status_code
        self.problem_type = problem_type
        self.request_id = request_id
        message = f"Disband API returned HTTP {status_code}"
        if problem_type:
            message += f" ({problem_type})"
        super().__init__(message)


class DisbandResponseError(DisbandServiceError):
    """Raised when Disband returns invalid or unexpected JSON."""


def _parse_env_file_value(line: str, variable_name: str) -> str | None:
    """Extract one simple dotenv assignment without evaluating shell syntax."""
    candidate = line.strip()
    if not candidate or candidate.startswith("#"):
        return None
    if candidate.startswith("export "):
        candidate = candidate[len("export "):].lstrip()

    name, separator, value = candidate.partition("=")
    if not separator or name.strip() != variable_name:
        return None

    value = value.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
        return value[1:-1].strip() or None

    # In unquoted dotenv values, a whitespace-prefixed # begins a comment.
    value = value.split(" #", maxsplit=1)[0].strip()
    return value or None


def _load_api_key() -> str:
    """Load the API key from the process environment or backend/.env."""
    for variable_name in (API_KEY_ENV_NAME, LEGACY_API_KEY_ENV_NAME):
        environment_key = os.environ.get(variable_name, "").strip()
        if environment_key:
            return environment_key

    try:
        env_contents = ENV_FILE_PATH.read_text(encoding="utf-8")
    except FileNotFoundError:
        env_contents = ""
    except OSError:
        raise DisbandConfigurationError("Could not read the Disband configuration file.") from None

    for line in env_contents.splitlines():
        for variable_name in (API_KEY_ENV_NAME, LEGACY_API_KEY_ENV_NAME):
            api_key = _parse_env_file_value(line, variable_name)
            if api_key:
                return api_key

    raise DisbandConfigurationError(
        f"{API_KEY_ENV_NAME} is not configured in the environment or backend/.env."
    ) from None


def _authorization_headers() -> dict[str, str]:
    """Build authentication headers without exposing the credential to callers."""
    return {"Authorization": f"Bearer {_load_api_key()}"}


def _problem_type(response: httpx.Response) -> str | None:
    """Read the documented problem type from an HTTP error, if present."""
    try:
        body = response.json()
    except (ValueError, UnicodeDecodeError):
        return None
    if not isinstance(body, dict):
        return None
    problem_type = body.get("type")
    if not isinstance(problem_type, str) or not problem_type.isascii():
        return None
    # Problem types are short machine-readable identifiers, not free-form
    # error text. Limit what can reach callers and logs.
    if not problem_type or len(problem_type) > 80 or not all(
        character.islower() or character.isdigit() or character == "-"
        for character in problem_type
    ):
        return None
    return problem_type


def _problem_request_id(response: httpx.Response, *, api_key: str = "") -> str | None:
    """Read Disband's documented request_id field, rejecting unsafe values."""
    try:
        body = response.json()
    except (ValueError, UnicodeDecodeError):
        return None
    if not isinstance(body, dict):
        return None
    request_id = body.get("request_id")
    if (
        not isinstance(request_id, str)
        or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}", request_id, flags=re.ASCII) is None
        or (api_key and api_key in request_id)
    ):
        return None
    return request_id


def is_terminal_status(status: object) -> bool:
    """Return whether a remote separation status is terminal."""
    return isinstance(status, str) and status in TERMINAL_STATUSES


def _validate_stems(stems: object) -> None:
    """Validate Disband's ready-stem shape, including silent stems."""
    if not isinstance(stems, dict) or not stems:
        raise DisbandResponseError("Disband returned a ready separation without valid stems.")

    for stem_name, stem_files in stems.items():
        if not isinstance(stem_name, str) or not stem_name or not isinstance(stem_files, dict):
            raise DisbandResponseError("Disband returned an invalid stem entry.")

        if "silent" in stem_files and stem_files["silent"] is not True:
            raise DisbandResponseError("Disband returned an invalid silent-stem flag.")
        if stem_files.get("silent") is True:
            # The documented silent shape has no format files.
            if len(stem_files) != 1:
                raise DisbandResponseError("Disband returned files for a silent stem.")
            continue

        formats = [name for name in stem_files if name != "silent"]
        if not formats:
            raise DisbandResponseError("Disband returned a stem without files or a silent flag.")
        for format_name in formats:
            file_info = stem_files[format_name]
            if (
                not isinstance(format_name, str)
                or not format_name
                or not isinstance(file_info, dict)
                or not isinstance(file_info.get("url"), str)
                or not file_info["url"]
                or not isinstance(file_info.get("bytes"), int)
                or isinstance(file_info.get("bytes"), bool)
                or file_info["bytes"] < 0
            ):
                raise DisbandResponseError("Disband returned an invalid stem file.")


def _validate_separation_response(data: object) -> dict[str, Any]:
    """Validate the response fields needed to identify and track a separation."""
    if not isinstance(data, dict):
        raise DisbandResponseError("Disband returned a JSON value that is not an object.")

    separation_id = data.get("id")
    status = data.get("status")
    if not isinstance(separation_id, str) or not separation_id:
        raise DisbandResponseError("Disband returned a separation without a valid id.")
    if not isinstance(status, str) or not status:
        raise DisbandResponseError("Disband returned an unsupported separation status.")
    if status == LOCAL_SUBMISSION_UNKNOWN_STATUS:
        raise DisbandResponseError("Disband returned a status reserved for local tracking.")
    if status == "ready":
        _validate_stems(data.get("stems"))
    return data


async def _request_json(
    method: str,
    path: str,
    *,
    params: list[tuple[str, str]] | None = None,
    audio_content: bytes | None = None,
    prefer_wait_seconds: int | None = None,
) -> Any:
    """Send one authenticated request and decode its JSON response.

    This helper deliberately does not retry. In particular, a create timeout
    or 5xx can have an ambiguous outcome and must not trigger a second POST.
    """
    headers = _authorization_headers()
    if audio_content is not None:
        headers["Content-Type"] = "application/octet-stream"
    if prefer_wait_seconds is not None:
        headers["Prefer"] = f"wait={prefer_wait_seconds}"

    try:
        async with httpx.AsyncClient(timeout=REQUEST_TIMEOUT) as client:
            response = await client.request(
                method,
                f"{API_BASE_URL}{path}",
                headers=headers,
                params=params,
                content=audio_content,
            )
    except httpx.TimeoutException:
        raise DisbandTimeoutError("The Disband API request timed out.") from None
    except httpx.RequestError:
        raise DisbandTransportError("Could not connect to the Disband API.") from None

    if not 200 <= response.status_code < 300:
        # The server controls problem.type. Never include an arbitrary value
        # (or any reflected credential) in an exception message or attribute.
        problem_type = _problem_type(response)
        api_key = headers.get("Authorization", "").removeprefix("Bearer ")
        if problem_type and api_key:
            problem_type = problem_type.replace(api_key, "[redacted]")
        request_id = _problem_request_id(response, api_key=api_key)
        raise DisbandHTTPError(response.status_code, problem_type, request_id)

    try:
        data = response.json()
    except (ValueError, json.JSONDecodeError):
        raise DisbandResponseError("Disband returned invalid JSON.") from None
    return data


async def create_separation(
    audio_content: bytes,
    *,
    name: str | None = None,
) -> dict[str, Any]:
    """Submit original audio bytes for the six main stems in MP3 format."""
    if not isinstance(audio_content, bytes) or not audio_content:
        raise ValueError("audio_content must be a non-empty bytes value.")
    if name is not None and (not isinstance(name, str) or not name.strip()):
        raise ValueError("name must be a non-empty string when provided.")

    params = [("stems", stem) for stem in MAIN_STEMS]
    params.append(("formats", MP3_FORMAT))
    if name is not None:
        params.append(("name", name))
    data = await _request_json(
        "POST",
        "/separations",
        params=params,
        audio_content=audio_content,
    )
    return _validate_separation_response(data)


async def get_separation_status(
    separation_id: str,
    *,
    wait_seconds: int | None = PREFER_WAIT_SECONDS,
) -> dict[str, Any]:
    """Fetch a separation status, optionally waiting up to 60 seconds."""
    if not isinstance(separation_id, str) or not separation_id:
        raise ValueError("separation_id must be a non-empty string.")
    if wait_seconds is not None and (
        isinstance(wait_seconds, bool)
        or not isinstance(wait_seconds, int)
        or not 0 <= wait_seconds <= PREFER_WAIT_SECONDS
    ):
        raise ValueError("wait_seconds must be an integer from 0 to 60, or None.")

    encoded_id = quote(separation_id, safe="")
    data = await _request_json(
        "GET",
        f"/separations/{encoded_id}",
        prefer_wait_seconds=wait_seconds,
    )
    return _validate_separation_response(data)


async def list_separations(*, limit: int | None = None) -> list[dict[str, Any]]:
    """Return all separations, following Disband's ``next`` cursor pages.

    ``limit`` controls the page size (1–100); when omitted, Disband applies its
    default. A repeated cursor is rejected to avoid an unbounded pagination loop.
    """
    if limit is not None and (
        isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 100
    ):
        raise ValueError("limit must be an integer from 1 to 100, or None.")

    results: list[dict[str, Any]] = []
    cursor: str | None = None
    seen_cursors: set[str] = set()
    while True:
        params: list[tuple[str, str]] = []
        if cursor is not None:
            params.append(("cursor", cursor))
        if limit is not None:
            params.append(("limit", str(limit)))

        page = await _request_json("GET", "/separations", params=params or None)
        if not isinstance(page, dict) or not isinstance(page.get("separations"), list):
            raise DisbandResponseError("Disband returned an invalid separations page.")
        for separation in page["separations"]:
            results.append(_validate_separation_response(separation))

        next_cursor = page.get("next")
        if next_cursor is None:
            return results
        if not isinstance(next_cursor, str) or not next_cursor:
            raise DisbandResponseError("Disband returned an invalid pagination cursor.")
        if next_cursor in seen_cursors:
            raise DisbandResponseError("Disband repeated a pagination cursor.")
        seen_cursors.add(next_cursor)
        cursor = next_cursor


def _validate_download_url(url: str) -> None:
    """Accept public HTTPS targets only; download requests carry no API headers."""
    try:
        parsed = urlsplit(url)
        host = parsed.hostname
        if (
            parsed.scheme != "https" or not host or parsed.username or parsed.password
            or parsed.port not in (None, 443) or parsed.fragment
        ):
            raise ValueError
        if host.lower() == "localhost" or host.lower().endswith(".localhost") or host.lower().endswith(".local"):
            raise ValueError
        try:
            address = ipaddress.ip_address(host)
        except ValueError:
            address = None
        if address is not None and not address.is_global:
            raise ValueError
    except (TypeError, ValueError):
        raise DisbandResponseError("Disband returned an invalid stem URL.") from None


async def download_stem(
    url: str,
    *,
    destination: str | os.PathLike[str],
    expected_bytes: int | None = None,
) -> int:
    """Stream a stem to a caller-owned temporary file without forwarding credentials.

    ``destination`` should be a temporary path on the same filesystem as the
    eventual stem. The caller should atomically rename it after validation.
    """
    _validate_download_url(url)
    if expected_bytes is not None and (type(expected_bytes) is not int or expected_bytes <= 0):
        raise DisbandResponseError("Disband returned an invalid stem size.")
    if expected_bytes is not None and expected_bytes > MAX_STEM_DOWNLOAD_BYTES:
        raise DisbandResponseError("Downloaded stem exceeds the size limit.")

    target = Path(destination)
    def discard_partial() -> None:
        if target is not None:
            try:
                target.unlink(missing_ok=True)
            except OSError:
                pass

    size = 0
    current_url = url
    try:
        async with httpx.AsyncClient(timeout=REQUEST_TIMEOUT, follow_redirects=False) as client:
            for redirect_count in range(6):
                _validate_download_url(current_url)
                async with client.stream("GET", current_url) as response:
                    if response.status_code in {301, 302, 303, 307, 308}:
                        location = response.headers.get("location")
                        if not location or redirect_count == 5:
                            raise DisbandResponseError("Stem download returned an invalid redirect.")
                        current_url = urljoin(current_url, location)
                        _validate_download_url(current_url)
                        continue
                    if response.status_code != 200:
                        raise DisbandHTTPError(response.status_code)
                    with target.open("wb") as output:
                        async for chunk in response.aiter_bytes():
                            size += len(chunk)
                            if size > MAX_STEM_DOWNLOAD_BYTES:
                                raise DisbandResponseError("Downloaded stem exceeds the size limit.")
                            if expected_bytes is not None and size > expected_bytes:
                                raise DisbandResponseError("Downloaded stem size did not match the response.")
                            output.write(chunk)
                        output.flush()
                        os.fsync(output.fileno())
                break
    except httpx.TimeoutException:
        discard_partial()
        raise DisbandTimeoutError("The stem download timed out.") from None
    except httpx.RequestError:
        discard_partial()
        raise DisbandTransportError("Could not download the stem.") from None
    except BaseException:
        discard_partial()
        raise
    if size <= 0 or (expected_bytes is not None and size != expected_bytes):
        discard_partial()
        raise DisbandResponseError("Downloaded stem size did not match the response.")
    return size
