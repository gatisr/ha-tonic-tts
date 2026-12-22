"""Tests for the REST client."""

from __future__ import annotations

from collections.abc import AsyncGenerator

import aiohttp
import pytest
from pytest_homeassistant.test_util.aiohttp import (
    AiohttpClientMocker,
)

from custom_components.tonic_tts.api import (
    TonicError,
    async_check_health,
    async_get_engines,
    async_get_voices,
    async_synthesize,
)
from custom_components.tonic_tts.const import MAX_CHARS
from homeassistant.core import HomeAssistant

from .conftest import NOT_FOUND_ENVELOPE, OMNIVOICE_ENGINE, URL


@pytest.fixture
async def session(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> AsyncGenerator[aiohttp.ClientSession]:
    """A client session routed to the mocker."""
    session = aioclient_mock.create_session(hass.loop)
    yield session
    await session.close()


async def _synthesize(
    session: aiohttp.ClientSession, message: str = "Sveiki"
) -> tuple[str, bytes]:
    return await async_synthesize(
        session, f"{URL}/", message, voice="M3", language="lv", steps=10, speed=1.0
    )


@pytest.mark.parametrize(
    ("response", "error"),
    [
        (
            {
                "status": 422,
                "json": {"detail": [{"loc": ["body", "speed"], "msg": "too slow"}]},
            },
            "HTTP 422: speed: too slow",
        ),
        (
            {"status": 422, "json": {"detail": [{"loc": [], "msg": "bad body"}]}},
            "HTTP 422: \\?: bad body",
        ),
        (
            {"status": 422, "json": {"detail": [{"loc": {"at": 1}, "msg": "odd"}]}},
            "HTTP 422: \\?: odd",
        ),
        (
            {"status": 400, "json": {"error": {"message": "unknown voice 'ZZ'"}}},
            "HTTP 400: unknown voice 'ZZ'",
        ),
        ({"status": 503, "text": "<html>down</html>"}, "HTTP 503: <html>down</html>"),
        ({"status": 502, "text": ""}, "HTTP 502: no details"),
        ({"json": {"error": "busy"}}, "response is not audio"),
        ({"exc": TimeoutError()}, "server unreachable: TimeoutError"),
        ({"exc": aiohttp.ClientError("refused")}, "server unreachable: refused"),
    ],
)
async def test_synthesize_errors(
    aioclient_mock: AiohttpClientMocker,
    session: aiohttp.ClientSession,
    response: dict[str, object],
    error: str,
) -> None:
    """Every way the server can fail becomes one readable TonicError."""
    aioclient_mock.post(f"{URL}/v1/tts", **response)
    with pytest.raises(TonicError, match=error):
        await _synthesize(session)


async def test_long_message_is_truncated(
    aioclient_mock: AiohttpClientMocker,
    session: aiohttp.ClientSession,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The trailing slash is dropped and only the start of a long text is sent."""
    aioclient_mock.post(f"{URL}/v1/tts", content=b"RIFF")
    assert await _synthesize(session, "a" * (MAX_CHARS + 1)) == ("wav", b"RIFF")
    assert len(aioclient_mock.mock_calls[0][2]["text"]) == MAX_CHARS
    assert f"cut to the first {MAX_CHARS}" in caplog.text


@pytest.mark.parametrize(
    "audio", [b"ID3\x04\x00", b"\xff\xfb\x90\x64", b"\xff\xf3\x48\xc4"]
)
async def test_mp3_is_recognised(
    aioclient_mock: AiohttpClientMocker, session: aiohttp.ClientSession, audio: bytes
) -> None:
    """MP3 is asked for by default and told apart by its first bytes."""
    aioclient_mock.post(f"{URL}/v1/tts", content=audio)
    assert await _synthesize(session) == ("mp3", audio)
    assert aioclient_mock.mock_calls[0][2]["response_format"] == "mp3"


async def test_voices_and_health(
    aioclient_mock: AiohttpClientMocker, session: aiohttp.ClientSession
) -> None:
    """Voices come from /v1/styles, health is returned as is."""
    aioclient_mock.get(
        f"{URL}/v1/styles",
        json={"styles": [{"name": "M1"}, {"kind": "broken"}, {"name": 7}]},
    )
    aioclient_mock.get(f"{URL}/v1/health", json={"status": "ok"})

    assert await async_get_voices(session, URL) == {"M1": None}
    assert await async_check_health(session, URL) == {"status": "ok"}


@pytest.mark.parametrize(
    ("response", "error"),
    [
        ({"text": "not json"}, "did not return JSON"),
        ({"json": ["a list"]}, "unexpected JSON"),
        ({"json": {"styles": None}}, "no style list"),
    ],
)
async def test_voices_bad_answer(
    aioclient_mock: AiohttpClientMocker,
    session: aiohttp.ClientSession,
    response: dict[str, object],
    error: str,
) -> None:
    """An answer that is not a style list is an error, not an empty list."""
    aioclient_mock.get(f"{URL}/v1/styles", **response)
    with pytest.raises(TonicError, match=error):
        await async_get_voices(session, URL)


async def test_engine(
    aioclient_mock: AiohttpClientMocker, session: aiohttp.ClientSession
) -> None:
    """The engine's limits are read, and "na" is not offered as a language."""
    aioclient_mock.get(f"{URL}/api/engines", json=[OMNIVOICE_ENGINE])
    engines = await async_get_engines(session, URL)
    assert engines is not None
    [engine] = engines
    assert engine.name == "omnivoice"
    assert engine.languages == ["lv", "en"]
    assert (engine.steps_default, engine.steps_min, engine.steps_max) == (16, 8, 32)


async def test_engine_turned_off_adds_nothing(
    aioclient_mock: AiohttpClientMocker, session: aiohttp.ClientSession
) -> None:
    """An engine the server reports as off gives no languages; no key means on."""
    off = {**OMNIVOICE_ENGINE, "name": "off", "enabled": False}
    on = {**OMNIVOICE_ENGINE, "name": "on", "enabled": True}
    aioclient_mock.get(f"{URL}/api/engines", json=[off, OMNIVOICE_ENGINE, on])
    engines = await async_get_engines(session, URL)
    assert engines is not None
    assert [e.name for e in engines] == ["omnivoice", "on"]


@pytest.mark.parametrize("body", [NOT_FOUND_ENVELOPE, {"detail": "Not Found"}])
async def test_engine_of_old_server(
    aioclient_mock: AiohttpClientMocker,
    session: aiohttp.ClientSession,
    body: dict[str, object],
) -> None:
    """A JSON 404 from tonic-studio or a plain Supertonic server means an old server."""
    aioclient_mock.get(f"{URL}/api/engines", status=404, json=body)
    assert await async_get_engines(session, URL) is None


@pytest.mark.parametrize("body", ["404 page not found", "<html>Not Found</html>"])
async def test_engine_foreign_404_is_an_error(
    aioclient_mock: AiohttpClientMocker, session: aiohttp.ClientSession, body: str
) -> None:
    """A proxy's 404 page is not an old server."""
    aioclient_mock.get(f"{URL}/api/engines", status=404, text=body)
    with pytest.raises(TonicError):
        await async_get_engines(session, URL)


@pytest.mark.parametrize(
    "response",
    [
        {"status": 500},
        {"json": {"name": "x"}},
        {"json": []},
        {"json": [{"name": "x"}]},
        {"text": "no json"},
        {"json": [{**OMNIVOICE_ENGINE, "steps": {"default": 99, "min": 8, "max": 32}}]},
        # 1e999 parses to inf, and int(inf) raises OverflowError
        {
            "text": '[{"name": "x", "languages": [],'
            ' "steps": {"default": 1e999, "min": 1, "max": 2}}]'
        },
    ],
)
async def test_engine_bad_answer(
    aioclient_mock: AiohttpClientMocker,
    session: aiohttp.ClientSession,
    response: dict[str, object],
) -> None:
    """Anything but a 404 or a complete answer is an error."""
    aioclient_mock.get(f"{URL}/api/engines", **response)
    with pytest.raises(TonicError):
        await async_get_engines(session, URL)
