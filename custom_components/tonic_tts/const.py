"""Constants for the Tonic TTS integration."""

from datetime import timedelta
from typing import Final

DOMAIN: Final = "tonic_tts"

CONF_VOICE: Final = "voice"
CONF_STEPS: Final = "steps"
CONF_SPEED: Final = "speed"
# The engines the server last listed, kept for when it is down at setup.
CONF_ENGINES: Final = "engines"

# One config entry is one server; each speaker on it (a voice with its own
# language and speed) is a config subentry with its own tts.* entity.
SUBENTRY_SPEAKER: Final = "speaker"

# Each speaker may name another tts.* entity to speak for it when the server
# does not answer, in a language that matches its own. No engine means no
# fallback: the caller gets the error, which is right when a missed
# announcement is better than one in the wrong voice.
SECTION_FALLBACK: Final = "fallback"
CONF_FALLBACK_ENGINE: Final = "fallback_engine"
CONF_FALLBACK_LANGUAGE: Final = "fallback_language"
CONF_FALLBACK_VOICE: Final = "fallback_voice"

DEFAULT_VOICE: Final = "M1"
DEFAULT_LANGUAGE: Final = "en"
DEFAULT_STEPS: Final = 5
DEFAULT_SPEED: Final = 1.0

# Quality presets offered in the speaker form; any other step count can still
# be typed. Synthesis time grows with the steps, so 20 takes twice as long as 10.
STEPS_PRESETS: Final = [5, 10, 20]
# The steps choice that sends none, so the server uses its engine's own default.
STEPS_SERVER_DEFAULT: Final = "default"

# The server's own validation limits; anything outside them is a 422.
STEPS_MIN: Final = 1
STEPS_MAX: Final = 100
SPEED_MIN: Final = 0.7
SPEED_MAX: Final = 2.0

# The language code Home Assistant cannot offer, which a server may list.
UNKNOWN_LANGUAGE: Final = "na"

# Languages of the Supertonic 3 model. The server also accepts "na" (unknown
# language), which is not a language code Home Assistant can offer.
SUPPORTED_LANGUAGES: Final = [
    "ar", "bg", "cs", "da", "de", "el", "en", "es", "et", "fi", "fr",
    "hi", "hr", "hu", "id", "it", "ja", "ko", "lt", "lv", "nl", "pl",
    "pt", "ro", "ru", "sk", "sl", "sv", "tr", "uk", "vi",
]  # fmt: skip

# The server synthesises roughly 3 s of speech per sentence. A very long
# message would sit in the request until Home Assistant gives up, so it is
# truncated instead: the start of an announcement is the part that matters.
MAX_CHARS: Final = 1200

# An answer Assist streams is spoken in pieces. After the first sentence, which
# goes alone so speech starts early, a piece gathers sentences until it has at
# least this many characters: the server keeps one intonation within a piece,
# and the answer is written faster than it is spoken, so waiting costs nothing.
STREAM_PIECE_CHARS: Final = 200
# A long first sentence would hold back the start of speech, so the first piece
# may also end at a clause (, : ; or a spaced dash) once it has this many characters.
STREAM_FIRST_MIN_CHARS: Final = 15
# The server's own pause between sentences, put back between pieces.
STREAM_PAUSE_SECONDS: Final = 0.3

# aiohttp would wait 300 s; a caller waiting for an announcement gives up long
# before that. A host that is off fails on connect, so the fallback starts soon.
REQUEST_TIMEOUT: Final = 45
# The engines that are slower than Supertonic get more time for a long text:
# model load allowance + SAFETY x real-time factor x spoken seconds, never
# below REQUEST_TIMEOUT. Measured worst cases (tonic-metal real-model
# runs): OmniVoice RTF 0.81 at 16 steps and up to 1.24 for a short text,
# worker load ~2.3 s; VoXtream's first (warm-up) synthesis RTF 0.9. Other
# engines, old servers and unknown catalogs keep REQUEST_TIMEOUT.
ENGINE_RTF: Final = {"omnivoice": 1.25, "voxtream": 0.9}
ENGINE_LOAD_SECONDS: Final = 2.3
TIMEOUT_SAFETY: Final = 2
SPEECH_CHARS_PER_SECOND: Final = 15
HEALTH_TIMEOUT: Final = 10
CONNECT_TIMEOUT: Final = 5

# How often the server is tried again while the fallback speaks for it.
RETRY_INTERVAL: Final = timedelta(minutes=1)

# A repair issue is raised while the fallback is in use, because a warning in
# the log is only found by someone who already suspects something is wrong.
ISSUE_FALLBACK_ACTIVE: Final = "fallback_active"
# And one while a speaker's fallback engine no longer exists.
ISSUE_FALLBACK_MISSING: Final = "fallback_missing"

# The reason is shown in a repair card and a state attribute, neither of which
# is a good place for a traceback-sized string.
MAX_REASON_CHARS: Final = 200

DOCS_FALLBACK_URL: Final = "https://github.com/gatisr/ha-tonic-tts#fallback-engine"


def fallback_issue_id(entry_id: str) -> str:
    """Repair issue id for an entry whose fallback is in use."""
    return f"{ISSUE_FALLBACK_ACTIVE}_{entry_id}"


def signal_fallback_changed(entry_id: str) -> str:
    """Dispatcher signal sent when an entry's fallback state changes."""
    return f"{DOMAIN}_fallback_changed_{entry_id}"


# Labels and engine names come from the server: strings only, cut to this.
MAX_LABEL_CHARS: Final = 60
# Longest voice name kept from the server (tonic-studio: ids ≤ 40, style names ≤ 64); longer ones are dropped.
MAX_VOICE_CHARS: Final = 64
# Longest language code accepted from the server ("zh-Hant-TW" is 10).
MAX_LANGUAGE_CODE_CHARS: Final = 16
# Voice kinds the server reports that are the user's own, listed first.
OWN_KINDS: Final = ("cloned", "custom")
KIND_BUILTIN: Final = "builtin"
# Engine names for servers that do not send a display name.
ENGINE_DISPLAY: Final = {
    "supertonic": "Supertonic",
    "omnivoice": "OmniVoice",
    "voxtream": "VoXtream",
}
# 400 code of a request for a voice whose engine the user switched off.
ERROR_ENGINE_DISABLED: Final = "engine_disabled"
