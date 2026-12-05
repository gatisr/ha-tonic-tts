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
    async_get_voices,
    async_synthesize,
)
from custom_components.tonic_tts.const import MAX_CHARS
from homeassistant.core import HomeAssistant

from .conftest import URL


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

    assert await async_get_voices(session, URL) == ["M1"]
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
