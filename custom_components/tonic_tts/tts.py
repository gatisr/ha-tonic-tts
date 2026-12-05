"""Text-to-speech entities for the speakers of a server.

The fallback sits in the engine rather than in a calling script, so every
caller (``tts.speak``, the voice pipeline, the UI) gets the same safety net. A
fallback that works is one nobody notices, so while it is in use the entry
raises a repair issue, and the entities and the "Fallback active" binary sensor
show it.
"""

from __future__ import annotations

from collections.abc import AsyncGenerator
from datetime import datetime
from pathlib import Path
from typing import Any

from homeassistant.components.tts import (
    ATTR_PREFERRED_FORMAT,
    ATTR_VOICE,
    DOMAIN as TTS_DOMAIN,
    TextToSpeechEntity,
    TTSAudioRequest,
    TtsAudioType,
    Voice,
    get_engine_instance,
)
from homeassistant.components.tts.const import DATA_TTS_MANAGER
from homeassistant.config_entries import ConfigEntryState, ConfigSubentry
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

from . import TonicConfigEntry
from .api import TonicError, async_synthesize
from .const import (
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
    MAX_REASON_CHARS,
    RETRY_INTERVAL,
    SPEED_MAX,
    SPEED_MIN,
    STEPS_MAX,
    STEPS_MIN,
    SUBENTRY_SPEAKER,
    SUPPORTED_LANGUAGES,
    fallback_issue_id,
    signal_fallback_changed,
)
from .entity import TonicEntity

PARALLEL_UPDATES = 0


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

    # A deleted fallback engine is only noticed during an outage, too late.
    issue_id = f"{ISSUE_FALLBACK_MISSING}_{entry.entry_id}"
    if missing:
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
    else:
        ir.async_delete_issue(hass, DOMAIN, issue_id)

    @callback
    def _async_engine_changed(event: Event[er.EventEntityRegistryUpdatedData]) -> None:
        """Set up again when an engine is removed or renamed, to check it anew."""
        if event.data["action"] == "remove" or "old_entity_id" in event.data:
            hass.config_entries.async_schedule_reload(entry.entry_id)

    entry.async_on_unload(
        async_track_entity_registry_updated_event(hass, engines, _async_engine_changed)
    )

    # Home Assistant replays cached messages without asking the engine, so a
    # house with only fixed announcements would never tell that the server is
    # back. A tiny synthesis, not /v1/health: a hung model still answers that.
    # A built-in voice, so a voice removed on the server cannot fail the check.
    async def _async_retry(_now: datetime) -> None:
        """While the fallback is in use, check whether the server speaks again."""
        if not entry.runtime_data.fallback_active:
            return
        try:
            await async_synthesize(
                async_get_clientsession(hass),
                entry.data[CONF_URL],
                "OK",
                voice=DEFAULT_VOICE,
                language=DEFAULT_LANGUAGE,
                steps=STEPS_MIN,
                speed=DEFAULT_SPEED,
            )
        except TonicError:
            return
        _async_fallback_ended(hass, entry)

    entry.async_on_unload(async_track_time_interval(hass, _async_retry, RETRY_INTERVAL))


class TonicTTSEntity(TonicEntity, TextToSpeechEntity):
    """One speaker: a voice with its own language, steps and speed."""

    # The entity is its speaker's device, named "Tonic <speaker>". The
    # unique id is the subentry id, so renaming the speaker never changes the
    # entity id automations point at.
    # The media browser sorts by entity.name, not the device's friendly name.
    _attr_has_entity_name = False
    _attr_supported_languages = SUPPORTED_LANGUAGES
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
            CONF_STEPS: speaker.data[CONF_STEPS],
            CONF_SPEED: speaker.data[CONF_SPEED],
        }
        self._attr_default_options = self._defaults
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, speaker.subentry_id)},
            entry_type=DeviceEntryType.SERVICE,
            name=self._attr_name,
            manufacturer="gatisr/ha-tonic-tts",
            model=f"Voice {speaker.data[CONF_VOICE]}",
            via_device_id=entry.runtime_data.server_device_id,
        )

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
        """Return the server's voices; every voice speaks every language."""
        return [Voice(name, name) for name in self._entry.runtime_data.voices]

    async def async_get_tts_audio(
        self, message: str, language: str, options: dict[str, Any]
    ) -> TtsAudioType:
        """Return audio from the server, or from the fallback engine."""
        settings = {**self._defaults, **options}
        try:
            steps = int(settings[CONF_STEPS])
            speed = float(settings[CONF_SPEED])
        except (TypeError, ValueError, OverflowError) as err:
            raise ServiceValidationError(f"Invalid steps or speed: {err}") from err
        # Checked here, not by the server: a call that asks for the impossible
        # is the caller's mistake and must not look like an outage.
        if not (STEPS_MIN <= steps <= STEPS_MAX and SPEED_MIN <= speed <= SPEED_MAX):
            raise ServiceValidationError(
                f"steps must be {STEPS_MIN}-{STEPS_MAX} and speed {SPEED_MIN}-{SPEED_MAX}"
            )

        try:
            spoken = await async_synthesize(
                async_get_clientsession(self.hass),
                self._entry.data[CONF_URL],
                message,
                voice=settings[ATTR_VOICE],
                language=language,
                steps=steps,
                speed=speed,
                audio_format="mp3"
                if options.get(ATTR_PREFERRED_FORMAT, "mp3") == "mp3"
                else "wav",
            )
        except TonicError as err:
            # 400/422: the server answered and refused this call (an unknown
            # voice, say), the caller's mistake again, not an outage. Other 4xx
            # (a proxy's 401/404, a 429) still fall back. A removed engine has
            # its own repair card.
            engine_id = self._fallback_engine_id
            if err.status in (400, 422) or not engine_id:
                raise HomeAssistantError(f"Tonic TTS failed: {err}") from err
            # Noted only once the fallback spoke: the card says it is speaking.
            result = await self._async_fallback(message, engine_id)
            self._async_fallback_used(err, engine_id)
            return result

        _async_fallback_ended(self.hass, self._entry)
        return spoken

    async def _async_fallback(self, message: str, engine_id: str) -> TtsAudioType:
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
        if self._entry.state is not ConfigEntryState.LOADED:
            return
        data = self._entry.runtime_data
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


@callback
def _async_fallback_ended(hass: HomeAssistant, entry: TonicConfigEntry) -> None:
    """Clear the repair issue and the fallback state once the server speaks."""
    if entry.state is not ConfigEntryState.LOADED:
        return
    # Unconditional: the issue outlives a restart, the flag may not.
    ir.async_delete_issue(hass, DOMAIN, fallback_issue_id(entry.entry_id))
    if not entry.runtime_data.fallback_active:
        return
    entry.runtime_data.fallback_active = False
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
