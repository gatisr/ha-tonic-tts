"""Thin client for the REST API of a Supertonic server."""

from __future__ import annotations

import json
import logging
from typing import Any

import aiohttp

from .const import CONNECT_TIMEOUT, HEALTH_TIMEOUT, MAX_CHARS, REQUEST_TIMEOUT

_LOGGER = logging.getLogger(__name__)


class TonicError(Exception):
    """Raised when the server did not give a usable answer."""

    def __init__(self, message: str, status: int | None = None) -> None:
        """Keep the HTTP status, if the server answered with one."""
        super().__init__(message)
        self.status = status


def _error_text(status: int, body: bytes) -> str:
    """Turn an error response into one readable line.

    The server answers in two shapes: FastAPI validation errors as
    ``{"detail": [{"loc": [...], "msg": ...}]}`` and its own errors as
    ``{"error": {"message": ...}}``. Without this, a repair card would only say
    "422 Unprocessable Entity".
    """
    try:
        data = json.loads(body)
    except ValueError:
        data = None

    message: Any = None
    if isinstance(data, dict):
        detail = data.get("detail")
        error = data.get("error")
        if isinstance(detail, list):
            parts = []
            for item in detail:
                if isinstance(item, dict):
                    loc = item.get("loc")
                    field = loc[-1] if isinstance(loc, list) and loc else "?"
                    parts.append(f"{field}: {item.get('msg')}")
            message = "; ".join(parts)
        elif detail:
            message = detail
        elif isinstance(error, dict):
            message = error.get("message")

    if not message:
        message = body[:200].decode(errors="replace").strip() or "no details"
    return f"HTTP {status}: {message}"


async def _async_request(
    session: aiohttp.ClientSession,
    method: str,
    url: str,
    total_seconds: float,
    **kwargs: Any,
) -> bytes:
    """Send a request and return the body, or raise TonicError."""
    try:
        async with session.request(
            method,
            url,
            timeout=aiohttp.ClientTimeout(
                total=total_seconds, sock_connect=CONNECT_TIMEOUT
            ),
            **kwargs,
        ) as response:
            body = await response.read()
            status = response.status
    except (aiohttp.ClientError, TimeoutError) as err:
        # A timeout's str() is empty, so fall back to its class name.
        reason = str(err) or type(err).__name__
        raise TonicError(f"server unreachable: {reason}") from err

    if status >= 400:
        raise TonicError(_error_text(status, body), status)
    return body


async def _async_get_json(
    session: aiohttp.ClientSession, url: str, path: str
) -> dict[str, Any]:
    """GET ``path`` and return the JSON object it answers with."""
    body = await _async_request(
        session, "GET", f"{url.rstrip('/')}{path}", HEALTH_TIMEOUT
    )
    try:
        data = json.loads(body)
    except ValueError as err:
        raise TonicError(f"{path} did not return JSON") from err
    if not isinstance(data, dict):
        raise TonicError(f"{path} returned unexpected JSON")
    return data


async def async_synthesize(
    session: aiohttp.ClientSession,
    url: str,
    message: str,
    *,
    voice: str,
    language: str,
    steps: int,
    speed: float,
    # MP3 (128 kbps) is about a fifth of the WAV's size and costs the server a
    # few ms next to seconds of synthesis.
    audio_format: str = "mp3",
) -> tuple[str, bytes]:
    """Return ``(extension, audio)`` for ``message``, or raise TonicError."""
    if len(message) > MAX_CHARS:
        _LOGGER.warning(
            "Message of %s characters cut to the first %s", len(message), MAX_CHARS
        )
    audio = await _async_request(
        session,
        "POST",
        f"{url.rstrip('/')}/v1/tts",
        REQUEST_TIMEOUT,
        json={
            "text": message[:MAX_CHARS],
            "voice": voice,
            "lang": language,
            "steps": steps,
            "speed": speed,
            "response_format": audio_format,
        },
    )

    # Some server versions answer errors with JSON and HTTP 200, so the status
    # code alone is not proof that we got audio. The format is read from the
    # bytes, as a server that ignores response_format still answers WAV.
    if audio.startswith(b"RIFF"):
        return "wav", audio
    if audio.startswith(b"ID3") or (
        len(audio) > 1 and audio[0] == 0xFF and audio[1] & 0xE0 == 0xE0
    ):
        return "mp3", audio
    raise TonicError(f"response is not audio ({len(audio)} bytes)")


async def async_check_health(
    session: aiohttp.ClientSession, url: str
) -> dict[str, Any]:
    """Return the server's health info (``model``, ``version``, ...)."""
    return await _async_get_json(session, url, "/v1/health")


async def async_get_voices(session: aiohttp.ClientSession, url: str) -> list[str]:
    """Return the voice names the server knows, built-in and imported."""
    data = await _async_get_json(session, url, "/v1/styles")
    styles = data.get("styles")
    if not isinstance(styles, list):
        raise TonicError("/v1/styles returned no style list")
    return [
        s["name"]
        for s in styles
        if isinstance(s, dict) and isinstance(s.get("name"), str)
    ]
