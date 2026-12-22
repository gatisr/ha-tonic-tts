"""Let the setup dialogs play a speaker before it is saved.

A flow dialog cannot play audio itself, but its description is rendered as
sanitised markdown that allows an ``<audio>`` element. So the flow synthesises
a sample, keeps it in memory under an unguessable token and puts a player
pointing at this view into the description.
"""

from __future__ import annotations

import secrets
from typing import Any

from aiohttp import web

from homeassistant.components.http import KEY_HASS, HomeAssistantView
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.util.hass_dict import HassKey

from .api import async_synthesize
from .const import CONF_SPEED, CONF_STEPS, CONF_VOICE, DOMAIN

PREVIEWS: HassKey[dict[str, tuple[str, bytes]]] = HassKey(f"{DOMAIN}_previews")

# shortcut: previews live in memory until 10 newer ones push them out; enough
# for one person clicking through a dialog, revisit if previews get shared.
MAX_PREVIEWS = 10

# "Hello, I am <name>." in every language the server speaks.
SAMPLES = {
    "ar": "مرحبا، أنا {name}.",
    "bg": "Здравейте, аз съм {name}.",
    "cs": "Dobrý den, jsem {name}.",
    "da": "Hej, jeg er {name}.",
    "de": "Hallo, ich bin {name}.",
    "el": "Γεια σας, είμαι {name}.",
    "en": "Hello, I am {name}.",
    "es": "Hola, soy {name}.",
    "et": "Tere, mina olen {name}.",
    "fi": "Hei, olen {name}.",
    "fr": "Bonjour, je suis {name}.",
    "hi": "नमस्ते, मैं {name} हूँ।",
    "hr": "Bok, ja sam {name}.",
    "hu": "Szia, {name} vagyok.",
    "id": "Halo, saya {name}.",
    "it": "Ciao, sono {name}.",
    "ja": "こんにちは、{name}です。",
    "ko": "안녕하세요, 저는 {name}입니다.",
    "lt": "Labas, aš esu {name}.",
    "lv": "Sveiki, es esmu {name}.",
    "nl": "Hallo, ik ben {name}.",
    "pl": "Cześć, jestem {name}.",
    "pt": "Olá, eu sou {name}.",
    "ro": "Bună, sunt {name}.",
    "ru": "Здравствуйте, я {name}.",
    "sk": "Dobrý deň, som {name}.",
    "sl": "Pozdravljeni, sem {name}.",
    "sv": "Hej, jag heter {name}.",
    "tr": "Merhaba, ben {name}.",
    "uk": "Вітаю, я {name}.",
    "vi": "Xin chào, tôi là {name}.",
}


class PreviewView(HomeAssistantView):
    """Serve a synthesised sample by its token."""

    url = "/api/tonic_tts/preview/{token}"
    name = "api:tonic_tts:preview"
    # Like Home Assistant's own /api/tts_proxy: an <audio> element sends no
    # auth header, and the random token is what keeps the sample private.
    requires_auth = False

    async def get(self, request: web.Request, token: str) -> web.Response:
        """Return the sample, or 404 once it was pushed out."""
        preview = request.app[KEY_HASS].data.get(PREVIEWS, {}).get(token)
        if preview is None:
            return web.Response(status=404)
        extension, audio = preview
        return web.Response(
            body=audio, content_type="audio/mpeg" if extension == "mp3" else "audio/wav"
        )


async def async_create_preview(
    hass: HomeAssistant, url: str, name: str, language: str, speaker: dict[str, Any]
) -> str:
    """Synthesise a sample for a speaker and return the URL it plays from.

    Raises TonicError when the server does not answer.
    """
    preview = await async_synthesize(
        async_get_clientsession(hass),
        url,
        SAMPLES.get(language, SAMPLES["en"]).format(name=name),
        voice=speaker[CONF_VOICE],
        language=language,
        steps=speaker.get(CONF_STEPS),
        speed=speaker[CONF_SPEED],
    )
    if PREVIEWS not in hass.data:
        hass.http.register_view(PreviewView())
    previews = hass.data.setdefault(PREVIEWS, {})
    token = secrets.token_urlsafe(16)
    previews[token] = preview
    while len(previews) > MAX_PREVIEWS:
        del previews[next(iter(previews))]
    return PreviewView.url.format(token=token)
