"""Text-to-speech entities for the speakers of a server.

The fallback sits in the engine rather than in a calling script, so every
caller (``tts.speak``, the voice pipeline, the UI) gets the same safety net. A
fallback that works is one nobody notices, so while it is in use the entry
raises a repair issue, and the entities and the "Fallback active" binary sensor
show it.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, AsyncIterator
from datetime import datetime
from pathlib import Path
import re
from typing import Any

from homeassistant.components.tts import (
    ATTR_PREFERRED_FORMAT,
    ATTR_VOICE,
    DOMAIN as TTS_DOMAIN,
    TextToSpeechEntity,
    TTSAudioRequest,
    TTSAudioResponse,
    Voice,
    _async_convert_audio,
    get_engine_instance,
)
from homeassistant.components.tts.const import DATA_TTS_MANAGER
from homeassistant.config_entries import ConfigSubentry
from homeassistant.const import CONF_LANGUAGE, CONF_URL
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import entity_registry as er, issue_registry as ir
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.event import (
    async_track_entity_registry_updated_event,
    async_track_time_interval,
)
from homeassistant.util import dt as dt_util

from . import TonicConfigEntry, TonicData, live_data, store_catalog
from .api import (
    Catalog,
    EngineDisabledError,
    TonicError,
    async_get_voices,
    async_resolve_engines,
    async_synthesize,
)
from .const import (
    CONF_ENGINES,
    CONF_FALLBACK_ENGINE,
    CONF_FALLBACK_LANGUAGE,
    CONF_FALLBACK_VOICE,
    CONF_SPEED,
    CONF_STEPS,
    CONF_VOICE,
    DEFAULT_LANGUAGE,
    DEFAULT_SPEED,
    DEFAULT_VOICE,
    DOCS_FALLBACK_URL,
    DOMAIN,
    ISSUE_FALLBACK_ACTIVE,
    ISSUE_FALLBACK_MISSING,
    MAX_CHARS,
    MAX_REASON_CHARS,
    REQUEST_TIMEOUT,
    RETRY_INTERVAL,
    SPEED_MAX,
    SPEED_MIN,
    STEPS_MAX,
    STEPS_MIN,
    STREAM_FIRST_MIN_CHARS,
    STREAM_PAUSE_SECONDS,
    STREAM_PIECE_CHARS,
    SUBENTRY_SPEAKER,
    fallback_issue_id,
    signal_fallback_changed,
)
from .entity import TonicEntity

PARALLEL_UPDATES = 0


def _async_report_missing(
    hass: HomeAssistant, entry: TonicConfigEntry, missing: list[str]
) -> None:
    """Raise or clear the repair issue for speakers whose fallback is gone."""
    # A deleted fallback engine is only noticed during an outage, too late.
    issue_id = f"{ISSUE_FALLBACK_MISSING}_{entry.entry_id}"
    if not missing:
        ir.async_delete_issue(hass, DOMAIN, issue_id)
        return
    ir.async_create_issue(
        hass,
        DOMAIN,
        issue_id,
        config_entry_id=entry.entry_id,
        is_fixable=False,
        severity=ir.IssueSeverity.WARNING,
        translation_key=ISSUE_FALLBACK_MISSING,
        translation_placeholders={
            "name": entry.title,
            "speakers": ", ".join(sorted(missing)),
        },
    )


def _probe_voice(first: str, voices: dict[str, str | None]) -> str:
    """Pick the configured voice, else M1, else the server's first voice."""
    if first in voices:
        return first
    # An engine without built-in voices (OmniVoice) has no M1.
    if DEFAULT_VOICE in voices or not voices:
        return DEFAULT_VOICE
    return next(iter(voices))


def _probe_language(catalog: Catalog, voice: str, first: str, language: str) -> str:
    """Return the speaker's language if its voice's engine speaks it, else a language that does."""
    engine = catalog.known_engine(voice)
    languages = engine.languages if engine else []
    if voice == first and (language in languages or not languages):
        return language
    return (
        DEFAULT_LANGUAGE
        if DEFAULT_LANGUAGE in languages or not languages
        else languages[0]
    )


async def _async_read_catalog(
    hass: HomeAssistant, entry: TonicConfigEntry, data: TonicData
) -> Catalog:
    """Read the server's catalog; the voices already known stand in for unreadable ones."""
    session = async_get_clientsession(hass)
    url = entry.data[CONF_URL]
    known = data.catalog.voices

    # Catalog reads never block the check: setup's rule.
    async def _voices() -> dict[str, str | None]:
        try:
            return await async_get_voices(session, url)
        except TonicError:  # keep the voices known; never replace what was not read
            return known

    voices, engines = await asyncio.gather(
        _voices(), async_resolve_engines(session, url, entry.data.get(CONF_ENGINES))
    )
    return Catalog.from_engines(voices, engines)


async def _async_check_recovery(hass: HomeAssistant, entry: TonicConfigEntry) -> None:
    """Synthesize a tiny message; end the fallback if the server speaks again."""
    speaker = next(
        (
            s.data
            for s in entry.subentries.values()
            if s.subentry_type == SUBENTRY_SPEAKER
        ),
        None,
    )
    if speaker is None:  # the last speaker was deleted while the fallback is active
        return
    first = speaker[CONF_VOICE]
    if (data := live_data(entry)) is None:
        return
    catalog = await _async_read_catalog(hass, entry, data)
    voice = _probe_voice(first, catalog.voices)
    try:
        await async_synthesize(
            async_get_clientsession(hass),
            entry.data[CONF_URL],
            "OK",
            voice=voice,
            language=_probe_language(catalog, voice, first, speaker[CONF_LANGUAGE]),
            steps=catalog.engine_of(voice).steps_min,
            speed=DEFAULT_SPEED,
        )
    except TonicError:
        return
    # Unloaded or reloaded during the awaits above: the catalog is the old setup's.
    if live_data(entry) is not data:
        return
    if not catalog.unknown:
        store_catalog(entry, data, catalog)
    _async_fallback_ended(hass, entry)


def _async_track_recovery(hass: HomeAssistant, entry: TonicConfigEntry) -> None:
    """Check periodically, while the fallback is in use, whether the server is back."""
    # Home Assistant replays cached messages without asking the engine, so a
    # house with only fixed announcements would never tell that the server is
    # back. A tiny synthesis, not /v1/health: a hung model still answers that.
    # The first speaker's voice if the server still has it, else its default
    # one, so a voice removed on the server cannot fail the check.
    checking = False  # a check still running makes the next tick skip

    async def _async_retry(_now: datetime) -> None:
        """While the fallback is in use, check whether the server speaks again."""
        nonlocal checking
        if not (data := live_data(entry)) or not data.fallback_active or checking:
            return
        checking = True
        try:
            await _async_check_recovery(hass, entry)
        finally:
            checking = False

    entry.async_on_unload(async_track_time_interval(hass, _async_retry, RETRY_INTERVAL))


async def async_setup_entry(
    hass: HomeAssistant,
    entry: TonicConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up one tts.* entity per speaker."""
    registry = er.async_get(hass)
    engines: set[str] = set()
    missing: list[str] = []
    for subentry in entry.subentries.values():
        if subentry.subentry_type != SUBENTRY_SPEAKER:
            continue
        async_add_entities(
            [TonicTTSEntity(entry, subentry)],
            config_subentry_id=subentry.subentry_id,
        )
        if stored := subentry.data.get(CONF_FALLBACK_ENGINE):
            if engine_id := er.async_resolve_entity_id(registry, stored):
                engines.add(engine_id)
            else:
                missing.append(subentry.title)
    _async_report_missing(hass, entry, missing)

    @callback
    def _async_engine_changed(event: Event[er.EventEntityRegistryUpdatedData]) -> None:
        """Set up again when an engine is removed or renamed, to check it anew."""
        if event.data["action"] == "remove" or "old_entity_id" in event.data:
            hass.config_entries.async_schedule_reload(entry.entry_id)

    entry.async_on_unload(
        async_track_entity_registry_updated_event(hass, engines, _async_engine_changed)
    )

    _async_track_recovery(hass, entry)


class TonicTTSEntity(TonicEntity, TextToSpeechEntity):
    """One speaker: a voice with its own language, steps and speed."""

    # The entity is its speaker's device, named "Tonic <speaker>". The
    # unique id is the subentry id, so renaming the speaker never changes the
    # entity id automations point at.
    # The media browser sorts by entity.name, not the device's friendly name.
    _attr_has_entity_name = False
    # Home Assistant converts whatever comes back to preferred_format (MP3 by
    # default); taking it here lets the server send lossless WAV for any other
    # format, so a satellite asking for FLAC gets no MP3 round trip.
    _attr_supported_options = [
        ATTR_VOICE,
        CONF_STEPS,
        CONF_SPEED,
        ATTR_PREFERRED_FORMAT,
    ]

    def __init__(self, entry: TonicConfigEntry, speaker: ConfigSubentry) -> None:
        """Initialise the entity from its speaker subentry."""
        super().__init__(entry)
        self._speaker = speaker.data
        self._attr_name = f"Tonic {speaker.title}"
        self._attr_unique_id = speaker.subentry_id
        self._attr_default_language = speaker.data[CONF_LANGUAGE]
        # As default options, the speaker's settings are part of Home
        # Assistant's TTS cache key: after changing the voice or speed, cached
        # audio made with the old ones is not replayed.
        self._defaults: dict[str, Any] = {
            ATTR_VOICE: speaker.data[CONF_VOICE],
            CONF_SPEED: speaker.data[CONF_SPEED],
        }
        if CONF_STEPS in speaker.data:
            self._defaults[CONF_STEPS] = speaker.data[CONF_STEPS]
        self._attr_default_options = self._defaults
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, speaker.subentry_id)},
            entry_type=DeviceEntryType.SERVICE,
            name=self._attr_name,
            manufacturer="gatisr/ha-tonic-tts",
            model=f"Voice {self._voice_label(entry, speaker.data[CONF_VOICE])}",
            via_device_id=data.server_device_id if (data := live_data(entry)) else None,
        )

    @staticmethod
    def _voice_label(entry: TonicConfigEntry, voice: str) -> str:
        data = live_data(entry)
        return data.catalog.voice_label(voice, with_engine=False) if data else voice

    @property
    def supported_languages(self) -> list[str]:
        """Follow the catalog, plus the speaker's own language.

        Home Assistant refuses a language not listed before our code runs, so
        the configured one is always listed: the server validates it and
        refuses what it cannot speak (the fallback covers outages only).
        """
        data = live_data(self._entry)
        languages = data.catalog.languages if data else []
        own = self._attr_default_language
        return languages if own in languages else [*languages, own]

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Expose the fallback state without having to open Repairs."""
        return {
            **self._fallback_attributes,
            "fallback_engine": self._fallback_engine_id,
        }

    @property
    def _fallback_engine_id(self) -> str | None:
        """Entity id of the fallback engine, stored by registry id to survive renames."""
        if stored := self._speaker.get(CONF_FALLBACK_ENGINE):
            return er.async_resolve_entity_id(er.async_get(self.hass), stored)
        return None

    @callback
    def async_get_supported_voices(self, language: str) -> list[Voice]:
        """Return the server's voices whose engine speaks the language."""
        data = live_data(self._entry)
        if data is None:
            return []
        catalog = data.catalog
        return [
            Voice(name, catalog.voice_label(name))
            for name in catalog.ordered_voices()
            # An engine not in the list is not checked, as in the form.
            if (engine := catalog.known_engine(name)) is None
            or language in engine.languages
        ]

    async def async_get_tts_audio(
        self, message: str, language: str, options: dict[str, Any]
    ) -> tuple[str, bytes]:
        """Return audio from the server, or from the fallback engine."""
        settings = self._settings(options)
        audio_format = (
            "mp3" if options.get(ATTR_PREFERRED_FORMAT, "mp3") == "mp3" else "wav"
        )
        try:
            spoken = await self._async_tonic(message, language, settings, audio_format)
        except TonicError as err:
            return await self._async_fallback_or_raise(err, message)
        _async_fallback_ended(self.hass, self._entry)
        return spoken

    async def async_stream_tts_audio(
        self, request: TTSAudioRequest
    ) -> TTSAudioResponse:
        """Speak an answer while Assist is still writing it, a piece at a time.

        Home Assistant routes every call here once an engine streams. A message
        that comes whole (``tts.speak``, a short answer) is spoken in one go, as
        before. Pieces are always MP3, the one format that joins by appending;
        Home Assistant converts it for a satellite that wants another.
        """
        language, options = request.language, request.options
        first = await anext(request.message_gen, "")
        second = await anext(request.message_gen, None)
        if second is None:
            extension, audio = await self.async_get_tts_audio(first, language, options)
            return TTSAudioResponse(extension, _async_once(audio))

        settings = self._settings(options)
        pieces = _async_pieces(first + second, request.message_gen)
        piece = await anext(pieces, "")
        try:
            extension, audio = await self._async_tonic(piece, language, settings, "mp3")
        except TonicError as err:
            # The rest goes with it: each piece would wait for the same timeout.
            message = " ".join([piece, *[p async for p in pieces]])
            extension, audio = await self._async_fallback_or_raise(err, message)
            return TTSAudioResponse(extension, _async_once(audio))
        if extension != "mp3":
            # A server that ignores response_format answers WAV, which does not
            # join, so the whole answer is synthesised again in one go.
            message = " ".join([piece, *[p async for p in pieces]])
            extension, audio = await self.async_get_tts_audio(
                message, language, options
            )
            return TTSAudioResponse(extension, _async_once(audio))
        _async_fallback_ended(self.hass, self._entry)
        pause = _mp3_silence(audio, STREAM_PAUSE_SECONDS)
        _, kbps, rate, channels = _mp3_format(audio) or (b"", None, None, None)

        async def data_gen() -> AsyncGenerator[bytes]:
            yield audio
            async for piece in pieces:
                try:
                    _, more = await self._async_tonic(piece, language, settings, "mp3")
                except TonicError as err:
                    # Part of the answer was already spoken in the server's
                    # voice; the fallback speaks the rest.
                    message = " ".join([piece, *[p async for p in pieces]])
                    fallback_extension, more = await self._async_fallback_or_raise(
                        err, message
                    )
                    yield pause
                    # Converted even from MP3: players stumble where the sample
                    # rate or MPEG version changes mid-stream.
                    async for chunk in _async_to_mp3(
                        self.hass,
                        fallback_extension,
                        more,
                        rate=rate,
                        channels=channels,
                        kbps=kbps,
                    ):
                        yield chunk
                    return
                yield pause + more[_id3_size(more) :]

        return TTSAudioResponse(extension, data_gen())

    def _settings(self, options: dict[str, Any]) -> tuple[str, int | None, float]:
        """Return the voice, steps and speed of a call, or raise for impossible ones."""
        settings = {**self._defaults, **options}
        try:
            # No steps: the server uses its engine's default.
            steps = int(settings[CONF_STEPS]) if CONF_STEPS in settings else None
            speed = float(settings[CONF_SPEED])
        except (TypeError, ValueError, OverflowError) as err:
            raise ServiceValidationError(f"Invalid steps or speed: {err}") from err
        # Checked here, not by the server: a call that asks for the impossible
        # is the caller's mistake and must not look like an outage.
        if not (
            (steps is None or STEPS_MIN <= steps <= STEPS_MAX)
            and SPEED_MIN <= speed <= SPEED_MAX
        ):
            raise ServiceValidationError(
                f"steps must be {STEPS_MIN}-{STEPS_MAX} and speed {SPEED_MIN}-{SPEED_MAX}"
            )
        return settings[ATTR_VOICE], steps, speed

    async def _async_tonic(
        self,
        message: str,
        language: str,
        settings: tuple[str, int | None, float],
        audio_format: str,
    ) -> tuple[str, bytes]:
        """Synthesise ``message`` on the server, or raise TonicError."""
        voice, steps, speed = settings
        data = live_data(self._entry)
        timeout = (
            data.catalog.synthesis_timeout(voice, min(len(message), MAX_CHARS))
            if data
            else REQUEST_TIMEOUT
        )
        return await async_synthesize(
            async_get_clientsession(self.hass),
            self._entry.data[CONF_URL],
            message,
            voice=voice,
            language=language,
            steps=steps,
            speed=speed,
            audio_format=audio_format,
            total_seconds=timeout,
        )

    async def _async_fallback_or_raise(
        self, err: TonicError, message: str
    ) -> tuple[str, bytes]:
        """Speak ``message`` with the fallback after the server failed, or raise."""
        # 400/422: the server answered and refused this call (an unknown
        # voice, say), the caller's mistake again, not an outage. Other 4xx
        # (a proxy's 401/404, a 429) still fall back. A removed engine has
        # its own repair card.
        engine_id = self._fallback_engine_id
        if isinstance(err, EngineDisabledError):
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="engine_disabled",
            ) from err
        if err.status in (400, 422) or not engine_id:
            raise HomeAssistantError(f"Tonic TTS failed: {err}") from err
        # Noted only once the fallback spoke: the card says it is speaking.
        result = await self._async_fallback(message, engine_id)
        self._async_fallback_used(err, engine_id)
        return result

    async def _async_fallback(self, message: str, engine_id: str) -> tuple[str, bytes]:
        """Speak ``message`` with this speaker's fallback engine."""
        settings = self._speaker
        engine = get_engine_instance(self.hass, engine_id)
        if not isinstance(engine, TextToSpeechEntity):
            raise HomeAssistantError(
                f"Tonic TTS failed and fallback engine {engine_id} is not available"
            )

        options = dict(engine.default_options or {})
        if voice := settings.get(CONF_FALLBACK_VOICE):
            options[ATTR_VOICE] = voice

        async def message_gen() -> AsyncGenerator[str]:
            yield message

        # The streaming entry point works for every engine: for one that does
        # not stream, Home Assistant routes it to async_get_tts_audio itself.
        # The fallback is often a cloud engine with its own ways to fail, so
        # whatever it raises is reported as "both engines failed".
        try:
            result = await engine.internal_async_stream_tts_audio(
                TTSAudioRequest(
                    settings.get(CONF_FALLBACK_LANGUAGE) or engine.default_language,
                    options,
                    message_gen(),
                )
            )
            audio = b"".join([chunk async for chunk in result.data_gen])
        except Exception as err:
            raise HomeAssistantError(
                f"Tonic TTS failed and fallback {engine_id} also failed: {err}"
            ) from err

        if not audio:
            raise HomeAssistantError(
                f"Tonic TTS failed and fallback {engine_id} returned no audio"
            )
        return result.extension, audio

    @callback
    def _async_fallback_used(self, err: TonicError, engine_id: str) -> None:
        """Raise or refresh the repair issue after the fallback spoke for the server."""
        # The entry may have unloaded during the slow synthesis; its runtime
        # data is gone then, but the audio is still worth returning.
        if (data := live_data(self._entry)) is None:
            return
        data.fallback_active = True
        data.last_fallback_at = dt_util.utcnow().isoformat()
        data.last_fallback_reason = str(err)[:MAX_REASON_CHARS]
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            fallback_issue_id(self._entry.entry_id),
            config_entry_id=self._entry.entry_id,
            is_fixable=False,
            # Persistent, so the card and the restored state agree after a
            # restart until the server answers again.
            is_persistent=True,
            # Kept with the issue, so last_fallback_at survives a restart.
            data={"at": data.last_fallback_at},
            learn_more_url=DOCS_FALLBACK_URL,
            severity=ir.IssueSeverity.WARNING,
            translation_key=ISSUE_FALLBACK_ACTIVE,
            translation_placeholders={
                "name": self._entry.title,
                "engine": engine_id,
                "reason": data.last_fallback_reason,
            },
        )
        async_dispatcher_send(self.hass, signal_fallback_changed(self._entry.entry_id))


# A sentence ends at . ! ? … ؟ or । followed by anything but a small letter
# (``_cut`` checks), at a full-width 。 ! or ?, or at a line break. Not after a
# digit: "3. decembrī" is an ordinal in Latvian and others.
_SENTENCE_END = re.compile(
    r"(?<=[^\d\s][.!?…؟।])[\"'»”)\]]*\s+(?=\S)"
    r"|(?<=[\u3002\uff01\uff1f])(?![\u3002\uff01\uff1f])\s*(?=\S)|\n\s*"
)
# A clause ends at , : or ; or after a spaced dash, and only where a space
# follows: "3,5" is a number, not a clause end.
_CLAUSE_END = re.compile(r"(?<=[,:;])\s+(?=\S)|(?<=\s[-\u2013\u2014])\s+(?=\S)")

# Layer III bitrates (kbps) of MPEG-1 and of MPEG-2/2.5, and MPEG-1's sample rates.
_MP3_KBPS = (0, 32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320)
_MP3_KBPS_V2 = (0, 8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160)
_MP3_RATES = (44100, 48000, 32000)
_MPEG_1, _MPEG_2, _MPEG_2_5 = 3, 2, 0  # version bits of the header's second byte
# MPEG-2 halves the base sample rates, MPEG-2.5 quarters them (shift right).
_MP3_RATE_SHIFT = {_MPEG_1: 0, _MPEG_2: 1, _MPEG_2_5: 2}
# Side info bytes after the 4-byte header, as (stereo, mono): where an Info/Xing tag starts.
_MP3_SIDE_V1, _MP3_SIDE_V2 = (32, 17), (17, 9)
_MP3_HEADER_BYTES = 4
_MP3_CRC_BYTES = 2  # after the header, when the protection bit is 0
_MP3_NO_CRC, _MP3_PADDING_BIT, _MP3_SYNC_BYTE, _MP3_NO_PADDING = 1, 0x02, 0xFF, 0xFD
_XING_TAGS = (b"Info", b"Xing")
_ID3_HEADER_BYTES, _ID3_SIZE_BITS = 10, 7  # the tag's size is 4 "syncsafe" bytes
_ID3_SIZE_OFFSET = 6  # after "ID3", version (2) and flags (1)
_MP3_SYNC, _MP3_LAYER_3, _MP3_RESERVED_VERSION = 0x7FF, 1, 1
_MP3_SAMPLES_V1, _MP3_SAMPLES_V2 = 1152, 576  # per frame
_MP3_FRAME_BYTES_V1, _MP3_FRAME_BYTES_V2 = 144_000, 72_000  # per kbps and Hz


def _cut(text: str, *, first: bool) -> int:
    """Return where the next piece of ``text`` ends, or 0 to wait for more."""
    ends = [
        m.end()
        for m in _SENTENCE_END.finditer(text)
        if "\n" in m.group() or not text[m.end()].islower()
    ]
    if first:
        # Whichever comes first: the first sentence, or a clause long enough
        # to be worth a piece of its own.
        clauses = [
            m.end()
            for m in _CLAUSE_END.finditer(text)
            if len(text[: m.start()].strip()) >= STREAM_FIRST_MIN_CHARS
        ]
        return min(ends[:1] + clauses[:1], default=0)
    if not ends:
        return 0
    return ends[-1] if ends[-1] >= STREAM_PIECE_CHARS else 0


async def _async_pieces(head: str, stream: AsyncIterator[str]) -> AsyncGenerator[str]:
    """Cut streamed text into pieces at sentence ends; the rest is the last piece."""
    buffer, first = head, True
    while True:
        while cut := _cut(buffer, first=first):
            piece, buffer = buffer[:cut].strip(), buffer[cut:]
            if piece:
                first = False
                yield piece
        if (chunk := await anext(stream, None)) is None:
            break
        buffer += chunk
    if piece := buffer.strip():
        yield piece


async def _async_once(audio: bytes) -> AsyncGenerator[bytes]:
    """Yield ``audio`` as the only chunk."""
    yield audio


def _id3_size(head: bytes) -> int:
    """Return the length of the ID3v2 tag ``head`` starts with, or 0."""
    if not head.startswith(b"ID3") or len(head) < _ID3_HEADER_BYTES:
        return 0
    size = 0
    for byte in head[_ID3_SIZE_OFFSET:_ID3_HEADER_BYTES]:
        size = size << _ID3_SIZE_BITS | byte
    return _ID3_HEADER_BYTES + size


def _mp3_frame(mp3: bytes) -> tuple[bytes, int, int, int, int] | None:
    """Return the header, kbps, sample rate, channels and byte length of the frame at the start."""
    if len(mp3) < _MP3_HEADER_BYTES or (mp3[0] << 3 | mp3[1] >> 5) != _MP3_SYNC:
        return None
    version, layer = (mp3[1] >> 3) & 3, (mp3[1] >> 1) & 3
    if layer != _MP3_LAYER_3 or version == _MP3_RESERVED_VERSION:
        return None
    kbps_index, rate_index = mp3[2] >> 4, (mp3[2] >> 2) & 3
    table = _MP3_KBPS if version == _MPEG_1 else _MP3_KBPS_V2
    if not 0 < kbps_index < len(table) or rate_index >= len(_MP3_RATES):
        return None
    rate = _MP3_RATES[rate_index] >> _MP3_RATE_SHIFT[version]
    kbps = table[kbps_index]
    per_kbps = _MP3_FRAME_BYTES_V1 if version == _MPEG_1 else _MP3_FRAME_BYTES_V2
    size = per_kbps * kbps // rate + bool(mp3[2] & _MP3_PADDING_BIT)
    channels = 1 if mp3[3] >> 6 == 3 else 2
    return mp3[:_MP3_HEADER_BYTES], kbps, rate, channels, size


def _mp3_format(mp3: bytes) -> tuple[bytes, int, int, int] | None:
    """Return the first audio frame's header, kbps, sample rate and channels."""
    # tonic-studio sends bare frames; servers encoding with ffmpeg put an ID3v2
    # tag before the first one, and an Info/Xing frame (not audio, and with a
    # bitrate of its own) after it.
    mp3 = mp3[_id3_size(mp3) :]
    if not (frame := _mp3_frame(mp3)):
        return None
    header, _, _, channels, size = frame
    side = (_MP3_SIDE_V1 if (header[1] >> 3) & 3 == _MPEG_1 else _MP3_SIDE_V2)[
        channels == 1
    ]
    crc = 0 if header[1] & _MP3_NO_CRC else _MP3_CRC_BYTES
    if mp3.startswith(_XING_TAGS, _MP3_HEADER_BYTES + crc + side):
        frame = _mp3_frame(mp3[size:])
    return frame[:4] if frame else None


def _async_to_mp3(
    hass: HomeAssistant,
    source: str,
    audio: bytes,
    *,
    rate: int | None,
    channels: int | None,
    kbps: int | None,
) -> AsyncGenerator[bytes]:
    """Convert ``audio`` to MP3 shaped like the stream so far, without ffmpeg's ID3 tag."""
    return _async_without_id3(
        _async_convert_audio(
            hass,
            source,
            _async_once(audio),
            "mp3",
            to_sample_rate=rate,
            to_sample_channels=channels,
            to_bitrate=kbps,
        )
    )


async def _async_without_id3(chunks: AsyncIterator[bytes]) -> AsyncGenerator[bytes]:
    """Drop a leading ID3v2 tag: in the middle of a joined stream it would break decoders."""
    head, skip = b"", None
    async for chunk in chunks:
        data = chunk
        if skip is None:
            head += chunk
            if len(head) < _ID3_HEADER_BYTES:
                continue
            skip, data, head = _id3_size(head), head, b""
        cut = min(skip, len(data))
        skip -= cut
        if data[cut:]:
            yield data[cut:]
    if head:  # too short to hold a tag
        yield head


def _mp3_silence(mp3: bytes, seconds: float) -> bytes:
    """Return silent frames shaped like the first frame of ``mp3``.

    A frame whose side info is all zeros carries no sound. Copying the first
    frame's header keeps version, bitrate and sample rate: decoders see one stream.
    """
    if not (mp3_format := _mp3_format(mp3)):
        return b""
    header, kbps, rate, _ = mp3_format
    v1 = (header[1] >> 3) & 3 == _MPEG_1
    size = (_MP3_FRAME_BYTES_V1 if v1 else _MP3_FRAME_BYTES_V2) * kbps // rate
    # Without the padding bit, every frame is exactly ``size`` bytes; no CRC.
    frame = bytes(
        (
            _MP3_SYNC_BYTE,
            header[1] | _MP3_NO_CRC,
            header[2] & _MP3_NO_PADDING,
            header[3],
        )
    ) + bytes(size - _MP3_HEADER_BYTES)
    return frame * round(seconds * rate / (_MP3_SAMPLES_V1 if v1 else _MP3_SAMPLES_V2))


@callback
def _async_fallback_ended(hass: HomeAssistant, entry: TonicConfigEntry) -> None:
    """Clear the repair issue and the fallback state once the server speaks."""
    if (data := live_data(entry)) is None:
        return
    # Unconditional: the issue outlives a restart, the flag may not.
    ir.async_delete_issue(hass, DOMAIN, fallback_issue_id(entry.entry_id))
    if not data.fallback_active:
        return
    data.fallback_active = False
    _async_forget_cached_audio(hass, entry.entry_id)
    async_dispatcher_send(hass, signal_fallback_changed(entry.entry_id))


@callback
def _async_forget_cached_audio(hass: HomeAssistant, entry_id: str) -> None:
    """Drop the cached audio of the server's speakers.

    Home Assistant cached what the fallback said under the speaker's key, so
    those messages would keep the fallback voice. tts.clear_cache would also
    drop every other engine's cache, and Home Assistant has no per-engine clear,
    so this edits the cache, whose keys end in the engine's entity id.
    """
    manager = hass.data[DATA_TTS_MANAGER]
    suffixes = tuple(
        f"_{entity.entity_id}"
        for entity in er.async_entries_for_config_entry(er.async_get(hass), entry_id)
        if entity.domain == TTS_DOMAIN
    )
    for key in [key for key in manager.mem_cache if key.endswith(suffixes)]:
        del manager.mem_cache[key]
    files = [
        manager.file_cache.pop(key)
        for key in list(manager.file_cache)
        if key.endswith(suffixes)
    ]

    def remove_files() -> None:
        for name in files:
            Path(manager.cache_dir, name).unlink(missing_ok=True)

    hass.async_add_executor_job(remove_files)
