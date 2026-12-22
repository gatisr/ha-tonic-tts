"""Thin client for the REST API of a Supertonic server."""

from __future__ import annotations

from dataclasses import dataclass
from http import HTTPStatus
import json
import logging
from typing import Any

import aiohttp

from .const import (
    CONNECT_TIMEOUT,
    DEFAULT_STEPS,
    ENGINE_DISPLAY,
    ENGINE_LOAD_SECONDS,
    ENGINE_RTF,
    ERROR_ENGINE_DISABLED,
    HEALTH_TIMEOUT,
    KIND_BUILTIN,
    MAX_CHARS,
    MAX_LABEL_CHARS,
    MAX_LANGUAGE_CODE_CHARS,
    MAX_VOICE_CHARS,
    OWN_KINDS,
    REQUEST_TIMEOUT,
    SPEECH_CHARS_PER_SECOND,
    STEPS_MAX,
    STEPS_MIN,
    SUPPORTED_LANGUAGES,
    TIMEOUT_SAFETY,
    UNKNOWN_LANGUAGE,
)

_LOGGER = logging.getLogger(__name__)


class TonicError(Exception):
    """Raised when the server did not give a usable answer."""

    def __init__(
        self, message: str, status: int | None = None, body: bytes = b""
    ) -> None:
        """Keep the HTTP status and body, if the server answered with them."""
        super().__init__(message)
        self.status = status
        self.body = body


class EngineDisabledError(TonicError):
    """The voice's engine is switched off on the server (HTTP 400)."""


def _short(value: Any) -> str:
    """Return a printable, bounded string from untrusted JSON, else ''."""
    if not isinstance(value, str):
        return ""
    return "".join(c for c in value if c.isprintable()).strip()[:MAX_LABEL_CHARS]


def _get[T](data: Any, key: str, kind: type[T]) -> T | None:
    """Return ``data[key]`` if ``data`` is a dict and the value is a ``kind``, else None.

    The one reader for values of server JSON (a bool is not an int).
    """
    value = data.get(key) if isinstance(data, dict) else None
    if isinstance(value, kind) and not (kind is int and isinstance(value, bool)):
        return value
    return None


def _error_code(body: bytes) -> str | None:
    """Return the ``error.code`` of the server's error envelope, if any."""
    try:
        data = json.loads(body)
    except ValueError:
        return None
    return _get(_get(data, "error", dict), "code", str)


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
    detail = _get(data, "detail", list)
    if detail is not None:
        parts = []
        for item in detail:
            if isinstance(item, dict):
                loc = _get(item, "loc", list)
                field = loc[-1] if loc else "?"
                parts.append(f"{field}: {_get(item, 'msg', str)}")
        message = "; ".join(parts)
    else:
        message = _get(data, "detail", str) or _get(
            _get(data, "error", dict), "message", str
        )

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
        if status == HTTPStatus.BAD_REQUEST and (
            _error_code(body) == ERROR_ENGINE_DISABLED
        ):
            raise EngineDisabledError(_error_text(status, body), status, body)
        raise TonicError(_error_text(status, body), status, body)
    return body


async def _async_get_json[T](
    session: aiohttp.ClientSession, url: str, path: str, kind: type[T]
) -> T:
    """GET ``path`` and return the JSON it answers with, which must be a ``kind``."""
    body = await _async_request(
        session, "GET", f"{url.rstrip('/')}{path}", HEALTH_TIMEOUT
    )
    try:
        data = json.loads(body)
    except ValueError as err:
        raise TonicError(f"{path} did not return JSON") from err
    if not isinstance(data, kind):
        raise TonicError(f"{path} returned unexpected JSON")
    return data


def _audio_extension(audio: bytes) -> str:
    """Return ``wav`` or ``mp3`` from the bytes, or raise TonicError.

    Some server versions answer errors with JSON and HTTP 200, so the status
    code alone is not proof that we got audio. A server that ignores
    response_format still answers WAV.
    """
    if audio.startswith(b"RIFF"):
        return "wav"
    if audio.startswith(b"ID3") or (
        len(audio) > 1 and audio[0] == 0xFF and audio[1] & 0xE0 == 0xE0
    ):
        return "mp3"
    raise TonicError(f"response is not audio ({len(audio)} bytes)")


async def async_synthesize(
    session: aiohttp.ClientSession,
    url: str,
    message: str,
    *,
    voice: str,
    language: str,
    steps: int | None,
    speed: float,
    # MP3 (128 kbps) is about a fifth of the WAV's size and costs the server a
    # few ms next to seconds of synthesis.
    audio_format: str = "mp3",
    total_seconds: float = REQUEST_TIMEOUT,
) -> tuple[str, bytes]:
    """Return ``(extension, audio)`` for ``message``, or raise TonicError."""
    if len(message) > MAX_CHARS:
        _LOGGER.warning(
            "Message of %s chars cut to the first %s", len(message), MAX_CHARS
        )
    audio = await _async_request(
        session,
        "POST",
        f"{url.rstrip('/')}/v1/tts",
        total_seconds,
        json={
            "text": message[:MAX_CHARS],
            "voice": voice,
            "lang": language,
            # Without steps the server uses the default of the voice's engine.
            **({"steps": steps} if steps is not None else {}),
            "speed": speed,
            "response_format": audio_format,
        },
    )

    return _audio_extension(audio), audio


async def async_check_health(
    session: aiohttp.ClientSession, url: str
) -> dict[str, Any]:
    """Return the server's health info (``model``, ``version``, ...)."""
    return await _async_get_json(session, url, "/v1/health", dict)


class Voices(dict[str, str | None]):
    """Voice name -> engine name, with the server's labels and kinds (if sent)."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        """Start without labels or kinds, as an old server sends none."""
        super().__init__(*args, **kwargs)
        self.labels: dict[str, str] = {}
        self.kinds: dict[str, str] = {}


async def async_get_voices(session: aiohttp.ClientSession, url: str) -> Voices:
    """Return the voices the server knows, each with its engine's name.

    An old server does not name the engine: ``None``, the default engine's.
    """
    data = await _async_get_json(session, url, "/v1/styles", dict)
    styles = _get(data, "styles", list)
    if styles is None:
        raise TonicError("/v1/styles returned no style list")
    voices = Voices()
    for s in styles:
        name = _get(s, "name", str)
        # Dropped, not cut: a cut id would name another voice.
        if not name or len(name) > MAX_VOICE_CHARS or not name.isprintable():
            continue
        voices[name] = _short(_get(s, "engine", str)) or None
        if label := _short(_get(s, "label", str)):
            voices.labels[name] = label
        kind = _get(s, "kind", str)
        if kind in (KIND_BUILTIN, *OWN_KINDS):
            voices.kinds[name] = kind
    return voices


@dataclass(frozen=True)
class Engine:
    """What one of the server's engines supports, from ``/api/engines``."""

    name: str
    languages: list[str]
    steps_default: int
    steps_min: int
    steps_max: int
    # The name to show; "" when the server sent none.
    display: str = ""


# What a server without /api/engines (a Supertonic one) is taken to support.
LEGACY_ENGINE = Engine(
    name="supertonic",
    languages=SUPPORTED_LANGUAGES,
    steps_default=DEFAULT_STEPS,
    steps_min=STEPS_MIN,
    steps_max=STEPS_MAX,
)


@dataclass
class Catalog:
    """The server's voices and engines; the first engine is its default."""

    voices: dict[str, str | None]
    engines: list[Engine]
    # Server unreachable and nothing stored: it is not known to be old, so
    # nothing is assumed about its engines and the server validates.
    unknown: bool = False
    # The server answered 404 with the old servers' error envelope: it is a
    # released Supertonic one without /api/engines.
    legacy: bool = False

    @classmethod
    def from_engines(
        cls, voices: dict[str, str | None], engines: list[Engine] | None
    ) -> Catalog:
        """Build from ``async_resolve_engines``: a list, [] (old server) or None (unknown)."""
        return cls(
            voices,
            engines or [LEGACY_ENGINE],
            unknown=engines is None,
            legacy=engines == [],
        )

    @property
    def languages(self) -> list[str]:
        """Every language any engine speaks, without repeats; the released ones when unknown."""
        if self.unknown:
            return SUPPORTED_LANGUAGES
        return list(dict.fromkeys(c for e in self.engines for c in e.languages))

    def engine_of(self, voice: str) -> Engine:
        """Return the engine a voice belongs to; unknown or unnamed ones use the default."""
        return self.known_engine(voice) or self.engines[0]

    def known_engine(self, voice: str) -> Engine | None:
        """Return the voice's engine; None when its engine name is not in the list."""
        if self.unknown:  # the placeholder engine is not the server's
            return None
        name = self.voices.get(voice)
        if name is None:
            # Unnamed: the old server's one engine; otherwise not known, not checked.
            return self.engines[0] if self.legacy else None
        return next((e for e in self.engines if e.name == name), None)

    def engine_name(self, name: str | None) -> str:
        """Return the engine's display name: the server's, else a known one, else its id."""
        if name is None:  # an unnamed voice belongs to the default engine
            name = self.engines[0].name
        engine = next((e for e in self.engines if e.name == name), None)
        return (engine and engine.display) or ENGINE_DISPLAY.get(name, name)

    def voice_label(self, voice: str, *, with_engine: bool = True) -> str:
        """Return what to show for a voice; the id when the server sent no label."""
        voices = self.voices
        if not isinstance(voices, Voices) or not (label := voices.labels.get(voice)):
            return voice
        if not with_engine or self.unknown:
            return label
        engine = self.engine_name(voices[voice])
        if voices.kinds.get(voice) in OWN_KINDS:
            return f"{label} \N{EM DASH} your voice \N{MIDDLE DOT} {engine}"
        return f"{label} \N{EM DASH} {engine}"

    def ordered_voices(self) -> list[str]:
        """Return the voice ids: the user's own first, then built-ins by engine."""
        voices = self.voices
        if not isinstance(voices, Voices) or not voices.labels:
            return list(voices)  # an old server: the released order
        order = {e.name: i for i, e in enumerate(self.engines)}

        def rank(voice: str) -> tuple[int, int]:
            if voices.kinds.get(voice) in OWN_KINDS:
                return 0, 0
            return 1, order.get(voices[voice] or self.engines[0].name, len(order))

        return sorted(voices, key=rank)  # stable: server order inside a group

    def synthesis_timeout(self, voice: str, chars: int) -> float:
        """Return the seconds to wait for ``chars`` characters of this voice's engine."""
        engine = self.known_engine(voice)
        if engine:
            rtf = ENGINE_RTF.get(engine.name)
        elif self.unknown or self.legacy:
            rtf = None
        else:  # a voice of no listed engine (server was down at start): assume the slowest
            rtf = (
                max((ENGINE_RTF.get(e.name, 0) for e in self.engines), default=0)
                or None
            )
        if rtf is None:
            return REQUEST_TIMEOUT
        spoken = chars / SPEECH_CHARS_PER_SECOND
        return max(REQUEST_TIMEOUT, ENGINE_LOAD_SECONDS + TIMEOUT_SAFETY * rtf * spoken)


def _required[T](data: Any, key: str, kind: type[T]) -> T:
    """Return ``_get(data, key, kind)``, or refuse the answer with TypeError."""
    value = _get(data, key, kind)
    if value is None:
        raise TypeError(f"{key}: expected {kind.__name__}")
    return value


def _language_code(lang: Any) -> str | None:
    """Return the entry's code (None for "na"); ValueError if empty or too long."""
    code = _required(lang, "code", str)
    if not 0 < len(code) <= MAX_LANGUAGE_CODE_CHARS or not code.isprintable():
        raise ValueError(f"language code of {len(code)} characters")
    return None if code == UNKNOWN_LANGUAGE else code


def _parse_engine(item: Any) -> Engine:
    """Read one ``/api/engines`` entry; TypeError or ValueError if unusable."""
    steps = _required(item, "steps", dict)
    engine = Engine(
        name=_short(_required(item, "name", str)),
        languages=[
            code
            for lang in _required(item, "languages", list)
            if (code := _language_code(lang))
        ],
        steps_default=_required(steps, "default", int),
        steps_min=_required(steps, "min", int),
        steps_max=_required(steps, "max", int),
        display=_short(_get(item, "display", str)),
    )
    if not engine.name:
        raise ValueError("engine without a name")
    if not STEPS_MIN <= engine.steps_min <= engine.steps_default <= engine.steps_max:
        raise ValueError("steps outside their range")
    if engine.steps_max > STEPS_MAX:
        raise ValueError("steps above what the form accepts")
    return engine


def _is_error_envelope(body: bytes) -> bool:
    """Whether the body is a JSON error from a server we speak to.

    Released tonic-studio answers a missing ``/api/*`` route with
    ``{"error": {...}}``, a plain Supertonic (FastAPI) server with
    ``{"detail": ...}``; a proxy's or another service's 404 page is neither.
    """
    try:
        data = json.loads(body)
    except ValueError:
        return False
    return _get(data, "error", dict) is not None or (
        isinstance(data, dict) and "detail" in data
    )


async def async_get_engines(
    session: aiohttp.ClientSession, url: str
) -> list[Engine] | None:
    """Return the server's engines, or None if it is too old to have /api/engines.

    Only the server's own 404 envelope says so; any other failure raises.
    """
    try:
        data = await _async_get_json(session, url, "/api/engines", list)
        # `enabled: false` is Off: no languages, no voices; a missing key is a legacy server
        engines = [
            _parse_engine(i) for i in data if _get(i, "enabled", bool) is not False
        ]
    except TonicError as err:
        if err.status == HTTPStatus.NOT_FOUND and _is_error_envelope(err.body):
            return None
        raise
    except (TypeError, ValueError) as err:
        raise TonicError("/api/engines returned unexpected JSON") from err
    if not engines:
        raise TonicError("/api/engines listed no engine")
    return engines


async def async_resolve_engines(
    session: aiohttp.ClientSession, url: str, stored: list[dict[str, Any]] | None
) -> list[Engine] | None:
    """Return the engine catalog by the one rule: fresh, legacy, stored or unknown.

    200 gives the fresh list; 404 with the JSON error envelope means an old server (``[]``, which the caller
    stores so it is remembered); any other failure keeps the stored list (``[]``
    still meaning an old server), and with nothing stored the server is unknown
    (None). The caller never fails on the catalog.
    """
    try:
        return await async_get_engines(session, url) or []
    except TonicError as err:
        _LOGGER.debug("Engine catalog not readable: %s", err)
        try:
            return None if stored is None else [Engine(**e) for e in stored]
        except TypeError:  # stored by another version: as if nothing was stored
            return None
