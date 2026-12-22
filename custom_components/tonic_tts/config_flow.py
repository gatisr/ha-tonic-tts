"""Config and speaker flows for Tonic TTS.

One config entry is one server; Reconfigure changes its URL.
Each speaker is a subentry with its own tts.* entity and, optionally, its own
fallback engine. The speaker steps are shared by the first setup and by the
speaker subentry flow.
"""

from __future__ import annotations

from collections.abc import Mapping
from contextlib import suppress
from typing import Any

import probatio
from yarl import URL

from homeassistant.components.tts import (
    DOMAIN as TTS_DOMAIN,
    TextToSpeechEntity,
    get_engine_instance,
)
from homeassistant.config_entries import (
    SOURCE_USER,
    ConfigEntry,
    ConfigEntryState,
    ConfigFlow,
    ConfigFlowResult,
    ConfigSubentryData,
    ConfigSubentryFlow,
    SubentryFlowResult,
)
from homeassistant.const import CONF_LANGUAGE, CONF_NAME, CONF_URL
from homeassistant.core import HomeAssistant, callback
from homeassistant.data_entry_flow import AbortFlow, FlowHandler, section
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.selector import (
    EntitySelector,
    EntitySelectorConfig,
    LanguageSelector,
    LanguageSelectorConfig,
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
    SelectOptionDict,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)
from homeassistant.util import language as language_util

from . import live_data, store_catalog
from .api import (
    LEGACY_ENGINE,
    Catalog,
    Engine,
    TonicError,
    async_check_health,
    async_get_voices,
    async_resolve_engines,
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
    DEFAULT_STEPS,
    DEFAULT_VOICE,
    DOMAIN,
    SECTION_FALLBACK,
    SPEED_MAX,
    SPEED_MIN,
    STEPS_MAX,
    STEPS_MIN,
    STEPS_PRESETS,
    STEPS_SERVER_DEFAULT,
    SUBENTRY_SPEAKER,
)
from .preview import async_create_preview

URL_SELECTOR = TextSelector(TextSelectorConfig(type=TextSelectorType.URL))
EXAMPLE_URL = "http://tonic.local:7788"

# What a speaker subentry stores; the fallback keys only when it has one.
SPEAKER_KEYS = (
    CONF_VOICE,
    CONF_LANGUAGE,
    CONF_STEPS,
    CONF_SPEED,
    CONF_FALLBACK_ENGINE,
    CONF_FALLBACK_LANGUAGE,
    CONF_FALLBACK_VOICE,
)

# The speaker form leads to a listen step with these two choices.
LISTEN_MENU = ["save", "speaker"]


def _clean_url(url: str) -> str:
    """Normalise a server URL (scheme, host case, port), so it is set up once."""
    url = url.strip()
    if "://" not in url:
        url = f"http://{url}"
    # A URL yarl cannot parse fails the connection check instead.
    with suppress(ValueError):
        url = str(URL(url))
    return url.rstrip("/")


def _server_title(url: str) -> str:
    """Title of a server set up next to another one, so the two stay apart."""
    return f"Tonic ({URL(url).host_port_subcomponent})"


async def _async_probe(
    hass: HomeAssistant, url: str, stored: list[dict[str, Any]] | None = None
) -> Catalog:
    """Check that the server answers and return its voices and engines."""
    session = async_get_clientsession(hass)
    await async_check_health(session, url)
    voices = await async_get_voices(session, url)
    return Catalog.from_engines(
        voices, await async_resolve_engines(session, url, stored)
    )


def _own_engines(hass: HomeAssistant) -> list[str]:
    """Tonic speakers, which cannot be a fallback.

    A speaker would fall back to another one whose server is down too: a loop,
    not a fallback. The entity selector both hides them and refuses them.
    """
    return [
        entity.entity_id
        for entity in er.async_get(hass).entities.values()
        if entity.platform == DOMAIN and entity.domain == TTS_DOMAIN
    ]


def _step_presets(engine: Engine) -> list[int]:
    """Step presets inside the server's range, or its default if none fits."""
    presets = [s for s in STEPS_PRESETS if engine.steps_min <= s <= engine.steps_max]
    return presets or [engine.steps_default]


def _steps_field(catalog: Catalog, voice: str) -> dict[Any, Any]:
    """Build the steps field; on an old server exactly the released one, never "default"."""
    legacy = catalog.legacy
    engine = catalog.known_engine(voice)
    # An engine the list does not name has no known range: no presets.
    presets = STEPS_PRESETS if legacy else _step_presets(engine) if engine else []
    options = [str(s) for s in presets]
    validators = (
        [probatio.Coerce(int), probatio.Range(min=STEPS_MIN, max=STEPS_MAX)]
        if legacy
        else [probatio.Any(STEPS_SERVER_DEFAULT, probatio.Coerce(int))]
    )
    default = str(DEFAULT_STEPS) if legacy else STEPS_SERVER_DEFAULT
    return {
        # Select values are strings. The range depends on the voice chosen in
        # this same form, so a typed step count is checked on submit.
        probatio.Required(CONF_STEPS, default=default): probatio.All(
            SelectSelector(
                SelectSelectorConfig(
                    options=options if legacy else [STEPS_SERVER_DEFAULT, *options],
                    custom_value=True,
                    mode=SelectSelectorMode.DROPDOWN,
                    translation_key=CONF_STEPS,
                )
            ),
            *validators,
        )
    }


def _voice_selector(catalog: Catalog) -> SelectSelector:
    """Pick a voice by its label; the value stays the voice id."""
    return SelectSelector(
        SelectSelectorConfig(
            options=[
                SelectOptionDict(value=v, label=catalog.voice_label(v))
                for v in catalog.ordered_voices()
            ],
            custom_value=True,
            mode=SelectSelectorMode.DROPDOWN,
        )
    )


def _speaker_schema(
    catalog: Catalog,
    voice: str,
    own_engines: list[str],
    *,
    fallback_collapsed: bool,
) -> probatio.Schema:
    """Build the speaker form, with the optional fallback as a collapsible section."""
    return probatio.Schema(
        {
            probatio.Optional(CONF_NAME): TextSelector(),
            probatio.Required(CONF_VOICE): _voice_selector(catalog),
            probatio.Required(CONF_LANGUAGE): LanguageSelector(
                # Unknown engines: any language, the server validates.
                LanguageSelectorConfig()
                if catalog.unknown
                else LanguageSelectorConfig(languages=catalog.languages)
            ),
            # Select values are strings. The range depends on the voice chosen
            # in this same form, so a typed step count is checked on submit.
            **_steps_field(catalog, voice),
            probatio.Required(CONF_SPEED, default=DEFAULT_SPEED): NumberSelector(
                NumberSelectorConfig(
                    min=SPEED_MIN,
                    max=SPEED_MAX,
                    step=0.05,
                    unit_of_measurement="\N{MULTIPLICATION SIGN}",
                    mode=NumberSelectorMode.SLIDER,
                )
            ),
            probatio.Required(SECTION_FALLBACK): section(
                probatio.Schema(
                    {
                        probatio.Optional(CONF_FALLBACK_ENGINE): EntitySelector(
                            EntitySelectorConfig(
                                domain=TTS_DOMAIN, exclude_entities=own_engines
                            )
                        )
                    }
                ),
                {"collapsed": fallback_collapsed},
            ),
        }
    )


def _new_speaker_defaults(hass: HomeAssistant, catalog: Catalog) -> dict[str, Any]:
    """Voice and language a new speaker starts with."""
    language = hass.config.language.split("-")[0]
    # An old server (404 on /api/engines) behaves as the released integration:
    # M1, its steps sent explicitly.
    if catalog.legacy:
        return {
            CONF_STEPS: LEGACY_ENGINE.steps_default,
            CONF_VOICE: DEFAULT_VOICE,
            CONF_LANGUAGE: language
            if language in catalog.languages
            else DEFAULT_LANGUAGE,
        }
    # An engine without built-in voices (OmniVoice) has no M1.
    voice = (
        DEFAULT_VOICE
        if DEFAULT_VOICE in catalog.voices or not catalog.voices
        else next(iter(catalog.voices))
    )
    # The language must be one the voice's own engine speaks.
    languages = catalog.engine_of(voice).languages
    if catalog.unknown:  # the server validates
        languages = [language]
    return {
        CONF_VOICE: voice,
        CONF_LANGUAGE: language
        if language in languages
        else (languages or [DEFAULT_LANGUAGE])[0],
    }


def _default_title(data: Mapping[str, Any]) -> str:
    """Title of an unnamed speaker; with the language, two of one voice stay apart."""
    return f"{data[CONF_VOICE]} ({data[CONF_LANGUAGE]})"


def _speaker_from_input(speaker: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    """Split collected speaker settings into the subentry title and data."""
    data = {key: speaker[key] for key in SPEAKER_KEYS if speaker.get(key)}
    return speaker.get(CONF_NAME) or _default_title(data), data


class _SpeakerSteps(FlowHandler[Any, Any, Any]):
    """Speaker form, fallback language and voice, listen, save.

    The first setup and the speaker subentry flow differ only in where the
    voices and the server URL come from and in how a speaker is saved.
    """

    def __init__(self) -> None:
        """Start with no speaker settings collected."""
        super().__init__()
        self._speaker: dict[str, Any] = {}

    def _catalog(self) -> Catalog:
        raise NotImplementedError

    def _server_url(self) -> str:
        raise NotImplementedError

    def _speaker_to_edit(self) -> dict[str, Any]:
        """Return the settings the form starts with."""
        raise NotImplementedError

    def _async_save(self, title: str, data: dict[str, Any]) -> Any:
        raise NotImplementedError

    def _apply_speaker_input(
        self, user_input: dict[str, Any]
    ) -> tuple[str | None, bool]:
        """Store the submitted form; return its fallback engine and whether looped."""
        # Back from the listen step, the fallback was already chosen.
        looped = bool(self._speaker)
        previous = self._speaker or self._speaker_to_edit()
        engine = user_input.pop(SECTION_FALLBACK, {}).get(CONF_FALLBACK_ENGINE)
        self._speaker = {**user_input, CONF_VOICE: user_input[CONF_VOICE].strip()}
        if self._speaker[CONF_STEPS] == STEPS_SERVER_DEFAULT:
            del self._speaker[CONF_STEPS]
        if engine:
            self._speaker[CONF_FALLBACK_ENGINE] = engine
            # Same engine and language as before: keep its language and voice
            # as defaults.
            if engine == previous.get(CONF_FALLBACK_ENGINE) and self._speaker[
                CONF_LANGUAGE
            ] == previous.get(CONF_LANGUAGE):
                for key in (CONF_FALLBACK_LANGUAGE, CONF_FALLBACK_VOICE):
                    if key in previous:
                        self._speaker[key] = previous[key]
        return engine, looped

    async def async_step_speaker(self, user_input: dict[str, Any] | None = None) -> Any:
        """Show the speaker form; next come the fallback steps or the listen step."""
        errors: dict[str, str] = {}
        if user_input is not None:
            engine, looped = self._apply_speaker_input(user_input)
            voice = self._speaker[CONF_VOICE]
            if not voice:
                # custom_value lets a blank voice through the selector.
                errors[CONF_VOICE] = "voice_required"
            elif (engine_of := self._known_engine(voice)) and self._speaker[
                CONF_LANGUAGE
            ] not in engine_of.languages:
                errors[CONF_LANGUAGE] = "language_not_supported"
            elif not self._steps_in_range(voice):
                errors[CONF_STEPS] = "steps_out_of_range"
            elif not engine or (looped and CONF_FALLBACK_LANGUAGE in self._speaker):
                return await self.async_step_listen()
            elif self._fallback_engine() is not None:
                return await self.async_step_fallback()
            else:
                errors["base"] = "fallback_not_found"
        return self._show_speaker_form(errors)

    def _show_speaker_form(self, errors: dict[str, str]) -> Any:
        current = self._speaker or self._speaker_to_edit()
        engine = current.get(CONF_FALLBACK_ENGINE)
        steps = current.get(
            CONF_STEPS,
            DEFAULT_STEPS if self._catalog().legacy else STEPS_SERVER_DEFAULT,
        )
        return self.async_show_form(
            step_id="speaker",
            data_schema=self.add_suggested_values_to_schema(
                _speaker_schema(
                    self._catalog(),
                    current[CONF_VOICE],
                    _own_engines(self.hass),
                    fallback_collapsed=not engine,
                ),
                {
                    **current,
                    CONF_STEPS: str(steps),
                    SECTION_FALLBACK: {CONF_FALLBACK_ENGINE: engine} if engine else {},
                },
            ),
            errors=errors,
            last_step=False,
        )

    def _steps_in_range(self, voice: str) -> bool:
        """Whether the chosen steps, if any, suit the voice's engine."""
        engine = self._known_engine(voice)
        steps = self._speaker.get(CONF_STEPS)
        low, high = (
            (engine.steps_min, engine.steps_max) if engine else (STEPS_MIN, STEPS_MAX)
        )
        return steps is None or low <= steps <= high

    def _known_engine(self, voice: str) -> Engine | None:
        """Return the voice's engine, or None when not known (server down at setup)."""
        return self._catalog().known_engine(voice)

    async def async_step_fallback(
        self, user_input: dict[str, Any] | None = None
    ) -> Any:
        """Pick the language the fallback engine speaks for this speaker."""
        if (engine := self._fallback_engine()) is None:
            return self.async_abort(reason="fallback_not_found")

        if user_input is not None:
            self._speaker.update(user_input)
            if engine.async_get_supported_voices(user_input[CONF_FALLBACK_LANGUAGE]):
                return await self.async_step_fallback_voice()
            self._speaker.pop(CONF_FALLBACK_VOICE, None)
            return await self.async_step_listen()

        languages = sorted(engine.supported_languages or [])
        language = self._speaker.get(CONF_FALLBACK_LANGUAGE)
        if language not in languages:
            language = (
                language_util.matches(self._speaker[CONF_LANGUAGE], languages)
                or [engine.default_language]
            )[0]
        schema = probatio.Schema(
            {
                probatio.Required(
                    CONF_FALLBACK_LANGUAGE, default=language
                ): LanguageSelector(LanguageSelectorConfig(languages=languages))
            }
        )
        return self.async_show_form(
            step_id="fallback",
            data_schema=schema,
            description_placeholders={"engine": self._speaker[CONF_FALLBACK_ENGINE]},
            last_step=False,
        )

    async def async_step_fallback_voice(
        self, user_input: dict[str, Any] | None = None
    ) -> Any:
        """Pick the fallback engine's voice, for engines that have several."""
        if (engine := self._fallback_engine()) is None:
            return self.async_abort(reason="fallback_not_found")

        if user_input is not None:
            self._speaker.pop(CONF_FALLBACK_VOICE, None)
            self._speaker.update(user_input)
            return await self.async_step_listen()

        voices = (
            engine.async_get_supported_voices(self._speaker[CONF_FALLBACK_LANGUAGE])
            or []
        )
        schema = probatio.Schema(
            {
                probatio.Optional(CONF_FALLBACK_VOICE): SelectSelector(
                    SelectSelectorConfig(
                        options=[
                            SelectOptionDict(value=voice.voice_id, label=voice.name)
                            for voice in voices
                        ],
                        mode=SelectSelectorMode.DROPDOWN,
                    )
                )
            }
        )
        return self.async_show_form(
            step_id="fallback_voice",
            data_schema=self.add_suggested_values_to_schema(schema, self._speaker),
            description_placeholders={"engine": self._speaker[CONF_FALLBACK_ENGINE]},
            last_step=False,
        )

    async def async_step_listen(self, user_input: dict[str, Any] | None = None) -> Any:
        """Play the speaker, then save it or go back and change it."""
        title, data = _speaker_from_input(self._speaker)
        spoken = self._speaker.get(CONF_NAME) or self._catalog().voice_label(
            data[CONF_VOICE], with_engine=False
        )
        try:
            src = await async_create_preview(
                self.hass, self._server_url(), spoken, data[CONF_LANGUAGE], data
            )
        except TonicError as err:
            # Saving still works: the server may only be down for a moment.
            return self.async_show_menu(
                step_id="listen_failed",
                menu_options=LISTEN_MENU,
                description_placeholders={"name": title, "reason": str(err)},
            )
        return self.async_show_menu(
            step_id="listen",
            menu_options=LISTEN_MENU,
            description_placeholders={
                "name": title,
                "player": f'<audio controls autoplay src="{src}"></audio>',
            },
        )

    # The same step with its own text when no sample plays; HA wants a method.
    async_step_listen_failed = async_step_listen

    async def async_step_save(self, user_input: dict[str, Any] | None = None) -> Any:
        """Store the speaker, its fallback engine by registry id to survive renames."""
        title, data = _speaker_from_input(self._speaker)
        if (engine := data.get(CONF_FALLBACK_ENGINE)) and (
            registered := er.async_get(self.hass).async_get(engine)
        ):
            data[CONF_FALLBACK_ENGINE] = registered.id
        return self._async_save(title, data)

    def _fallback_engine(self) -> TextToSpeechEntity | None:
        """Return the chosen fallback engine, if it is a loaded tts entity."""
        engine = get_engine_instance(self.hass, self._speaker[CONF_FALLBACK_ENGINE])
        return engine if isinstance(engine, TextToSpeechEntity) else None


class TonicTTSConfigFlow(_SpeakerSteps, ConfigFlow, domain=DOMAIN):
    """Add a server with its first speaker."""

    VERSION = 1

    def __init__(self) -> None:
        """Start with nothing known about the server."""
        super().__init__()
        self._url = ""
        self._server_catalog = Catalog({}, [LEGACY_ENGINE], unknown=True)

    @classmethod
    @callback
    def async_get_supported_subentry_types(
        cls, config_entry: ConfigEntry
    ) -> dict[str, type[ConfigSubentryFlow]]:
        """Speakers are added and edited as subentries."""
        return {SUBENTRY_SPEAKER: SpeakerSubentryFlow}

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask for the server URL."""
        errors: dict[str, str] = {}
        if user_input is not None:
            url = _clean_url(user_input[CONF_URL])
            # A dialog closed by a page reload leaves its flow running until
            # restart; it must not block a new attempt. Duplicates are still
            # refused: here, and Home Assistant aborts the other flows for the
            # same server once one of them creates the entry.
            await self.async_set_unique_id(url, raise_on_progress=False)
            self._abort_if_unique_id_configured()
            try:
                self._server_catalog = await _async_probe(self.hass, url)
            except TonicError:
                errors["base"] = "cannot_connect"
            else:
                self._url = url
                result: ConfigFlowResult = await self.async_step_speaker()
                return result

        schema = probatio.Schema({probatio.Required(CONF_URL): URL_SELECTOR})
        return self.async_show_form(
            step_id="user",
            data_schema=self.add_suggested_values_to_schema(schema, user_input or {}),
            description_placeholders={"example_url": EXAMPLE_URL},
            errors=errors,
        )

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Change the server URL in place; the speakers stay."""
        entry = self._get_reconfigure_entry()
        errors: dict[str, str] = {}
        if user_input is not None:
            url = _clean_url(user_input[CONF_URL])
            moved = url != entry.data[CONF_URL]
            if moved:
                errors = await self._async_check_new_url(url)
            if not errors:
                # A title naming the old address follows the move.
                title = entry.title
                if title == _server_title(entry.data[CONF_URL]):
                    title = _server_title(url)
                data = {**entry.data, CONF_URL: url}
                if moved:
                    data.pop(CONF_ENGINES, None)  # they belong to the old server
                # The update listener reloads the entry.
                return self.async_update_and_abort(
                    entry,
                    data=data,
                    unique_id=url,
                    title=title,
                )

        schema = probatio.Schema({probatio.Required(CONF_URL): URL_SELECTOR})
        return self.async_show_form(
            step_id="reconfigure",
            data_schema=self.add_suggested_values_to_schema(
                schema, user_input or entry.data
            ),
            description_placeholders={"example_url": EXAMPLE_URL},
            errors=errors,
        )

    async def _async_check_new_url(self, url: str) -> dict[str, str]:
        """Return form errors for a changed server URL, if any."""
        if self.hass.config_entries.async_entry_for_domain_unique_id(DOMAIN, url):
            return {CONF_URL: "already_configured"}
        try:
            await async_check_health(async_get_clientsession(self.hass), url)
        except TonicError:
            return {CONF_URL: "cannot_connect"}
        return {}

    def _catalog(self) -> Catalog:
        return self._server_catalog

    def _server_url(self) -> str:
        return self._url

    def _speaker_to_edit(self) -> dict[str, Any]:
        return _new_speaker_defaults(self.hass, self._catalog())

    def _async_save(self, title: str, data: dict[str, Any]) -> ConfigFlowResult:
        """Create the entry with its first speaker."""
        return self.async_create_entry(
            title=_server_title(self._url)
            if self._async_current_entries()
            else "Tonic",
            data={CONF_URL: self._url},
            subentries=[
                ConfigSubentryData(
                    subentry_type=SUBENTRY_SPEAKER,
                    title=title,
                    data=data,
                    unique_id=None,
                )
            ],
        )


class SpeakerSubentryFlow(_SpeakerSteps, ConfigSubentryFlow):
    """Add or edit one speaker of a server."""

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        """Add a speaker."""
        return await self._async_start()

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        """Edit a speaker."""
        return await self._async_start()

    async def _async_start(self) -> SubentryFlowResult:
        # The voice list comes from the loaded entry.
        entry = self._get_entry()
        result: SubentryFlowResult
        before = live_data(entry)
        if entry.state is not ConfigEntryState.LOADED or before is None:
            result = self.async_abort(reason="entry_not_loaded")
        else:
            # Read again: the server may have been down at setup or got new
            # voices since. The entities offer the fresh list too.
            catalog = None
            with suppress(TonicError):
                catalog = await _async_probe(
                    self.hass, entry.data[CONF_URL], entry.data.get(CONF_ENGINES)
                )
            # Unloaded, reloaded or moved to another server during the probe.
            if live_data(entry) is not before:
                result = self.async_abort(reason="entry_not_loaded")
            else:
                if catalog:
                    store_catalog(entry, before, catalog)
                result = await self.async_step_speaker()
        return result

    def _catalog(self) -> Catalog:
        data = live_data(self._get_entry())
        if data is None:  # unloaded while the form was open
            raise AbortFlow("entry_not_loaded")
        return data.catalog

    def _server_url(self) -> str:
        url: str = self._get_entry().data[CONF_URL]
        return url

    def _speaker_to_edit(self) -> dict[str, Any]:
        if self.source == SOURCE_USER:
            return _new_speaker_defaults(self.hass, self._catalog())
        speaker = self._get_reconfigure_subentry()
        data = dict(speaker.data)
        # The form works with entity ids; a removed engine leaves the field empty.
        if (stored := data.pop(CONF_FALLBACK_ENGINE, None)) and (
            engine := er.async_resolve_entity_id(er.async_get(self.hass), stored)
        ):
            data[CONF_FALLBACK_ENGINE] = engine
        # An unnamed speaker keeps following its voice and language.
        if speaker.title == _default_title(data):
            return data
        return {CONF_NAME: speaker.title, **data}

    def _async_save(self, title: str, data: dict[str, Any]) -> SubentryFlowResult:
        """Create the speaker, or replace the edited one's settings."""
        if self.source == SOURCE_USER:
            return self.async_create_entry(title=title, data=data)
        return self.async_update_and_abort(
            self._get_entry(), self._get_reconfigure_subentry(), title=title, data=data
        )
