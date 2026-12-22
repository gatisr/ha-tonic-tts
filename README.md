<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="custom_components/tonic_tts/brand/dark_logo@2x.png">
    <img alt="Tonic TTS" src="custom_components/tonic_tts/brand/logo@2x.png" height="96">
  </picture>
</p>

<p align="center">Local, private text-to-speech for Home Assistant, using your own <a href="https://github.com/supertone-inc/supertonic">Supertonic</a> server, with a fallback voice for when it is down.</p>

<p align="center">
  <a href="https://github.com/gatisr/ha-tonic-tts/actions/workflows/ci.yaml"><img alt="CI" src="https://github.com/gatisr/ha-tonic-tts/actions/workflows/ci.yaml/badge.svg"></a>
  <a href="https://github.com/gatisr/ha-tonic-tts/actions/workflows/validate.yaml"><img alt="Validate" src="https://github.com/gatisr/ha-tonic-tts/actions/workflows/validate.yaml/badge.svg"></a>
  <a href="https://github.com/gatisr/ha-tonic-tts/releases"><img alt="Release" src="https://img.shields.io/github/v/release/gatisr/ha-tonic-tts"></a>
  <img alt="Home Assistant 2026.11+" src="https://img.shields.io/badge/Home%20Assistant-2026.11%2B-41BDF5">
</p>

## Features

- **Runs on your network.** No cloud account, no API key; announcements keep working when the internet does not.
- **Several speakers per server.** Each speaker is a voice with its own name, language and speed, and its own `tts.*` entity. Voices imported on the server, including cloned ones, show up too.
- **Many languages.** Supertonic speaks 31, OmniVoice more; each voice's engine decides. Each speaker has a default language; any call can ask for another one, or another voice.
- **Answers start speaking early.** When an AI conversation agent writes a longer Assist answer, the speaker starts on the first sentence while the rest is still being written.
- **A fallback per speaker.** If the server does not answer, another `tts.*` engine (Piper, Edge TTS, Home Assistant Cloud, ...) speaks instead, in a language matching the speaker.
- **A fallback you notice.** While the fallback is in use you get a repair card, a "Fallback active" binary sensor and state attributes, so it never goes quiet unnoticed.
- **Set up in the UI.** Speakers, each with its optional fallback, with **Add speaker**; the server URL under **Reconfigure**. Renaming never changes an entity id.

## How it works

![tts.speak goes to the Tonic entity. If the server answers, its voice speaks. If not and the fallback is on, the fallback engine speaks and a repair card and the binary sensor report it. If the fallback is off, the caller gets an error.](docs/images/flow.svg)

The fallback sits in the engine, not in your scripts, so `tts.speak`, Assist and the media browser all get it.

## Requirements

- Home Assistant **2026.11** or newer.
- A server reachable from Home Assistant: tonic-studio (port 7788) or tonic-metal (7789). For a plain Supertonic server:

  ```sh
  pip install 'supertonic[serve]'
  supertonic serve --host 0.0.0.0 --port 7788
  ```

  The server has no authentication, so keep it on your local network.

## Installation

### Marketplace

1. In Home Assistant, open **Settings → Marketplace**.
2. Select **Add from link** and enter `https://github.com/gatisr/ha-tonic-tts`.
3. Select **Tonic TTS → Install**. Setup starts right away.

### Manual

1. Copy `custom_components/tonic_tts` into the `custom_components` folder of your Home Assistant configuration.
2. Restart Home Assistant.

## Setup

[![Open your Home Assistant instance and start setting up Tonic TTS.](https://my.home-assistant.io/badges/config_flow_start.svg)](https://my.home-assistant.io/redirect/config_flow_start/?domain=tonic_tts)

1. **Settings → Devices & services → Add integration → Tonic TTS**, or use the button above.
2. Enter the server URL, for example `http://tonic.local:7788`. Home Assistant checks that it answers.
3. Set up the first speaker: name, voice from the server's list, default language, quality and speed.
4. Select **Next** (after the [fallback](#fallback-engine) steps, if you picked an engine) to hear a sample, then **Save**, or **Change settings** to go back with your choices kept and try another voice or speed.

You get a **Tonic** server device with the "Fallback active" sensor, and a **Tonic &lt;name&gt;** device with the speaker's `tts.tonic_<name>` entity.

## Speakers

A speaker is one voice with its own settings, exposed as its own text-to-speech entity. To have a male and a female voice, or one voice in two languages, add two speakers.

- **Add**: on the integration page, select **Add speaker**. You hear a sample before anything is saved.
- **Edit or remove**: use the menu next to the speaker. Renaming changes the display name only; the entity id stays.

| Setting | Default | What it does |
| --- | --- | --- |
| Name | voice (language), e.g. M1 (lv) | Display name of the device and entity. Left empty, it follows the voice and language, also after an edit. |
| Voice | M1 | Any voice the server offers: Supertonic built-in voices (M1-M5, F1-F5), VoXtream built-in voices (such as lv-female), OmniVoice voices, imported or cloned ones. The language must be one the voice's engine speaks. The list is read from the server each time the dialog opens; a current server names each voice ("Anna — your voice · OmniVoice", "M1 — Supertonic"), your own voices first, then built-ins by engine. An older server shows the plain ids. A voice of an engine switched off in the server gives a clear error and no fallback. |
| Default language | your Home Assistant language, else English | Used when a call does not name one. Assist always passes the language of its pipeline. |
| Quality | Server default | Server default (the engine of the voice decides; an old server without `/api/engines` still gets 5; a server that is unreachable while the speaker is saved gets no steps and uses its own default, 10 for tonic-studio), or Fast (5), Balanced (10) or Best (20), or type a step count within the voice's engine range (1-100 for Supertonic, 8-32 for OmniVoice, fixed 1 for VoXtream). This is what decides how fast a message is ready: time grows with the steps (a 14 s message took 1.6 s, 2.9 s and 5.8 s on a laptop CPU). Best sounds only slightly better than Balanced. |
| Speed | 1.0× | 0.7-2.0. Not used by engines without speed control (OmniVoice, VoXtream). |

## Server

**Reconfigure** (in the entry's ⋮ menu on the integration page) changes the server URL. Change it when the server moves: Home Assistant checks the new address before saving, and the speakers stay.

**Timeout.** A synthesis waits 45 s. For OmniVoice and VoXtream voices a long text gets more: 2.3 s for the model load plus twice the engine's measured real-time factor (1.25 and 0.9) per second of speech at 15 characters per second, up to the 1200-character limit. Supertonic, old servers and unknown catalogs always wait 45 s.

## Fallback engine

When the server does not answer, another engine can speak for a speaker instead, so an announcement is not lost because a container restarted. Each speaker has its own fallback, so a Latvian speaker can fall back to a Latvian voice and an English one to an English voice.

### Turn it on

1. In the speaker form (first setup, **Add speaker** or the speaker's **Edit**), open **Fallback engine (optional)** and pick an engine. Any `tts.*` entity works except a Tonic speaker (two speakers falling back to each other would loop).
2. **Next**: pick the language the engine speaks. One matching the speaker's language is suggested.
3. If the engine offers several voices for that language, pick one. Engines that put the voice into the language name skip this step.
4. Listen to the speaker and **Save**. Going back with **Change settings** skips steps 2 and 3 while the engine and the speaker's language stay the same.

Clear the engine again and a failed synthesis raises an error instead, which is the better choice when no message is better than one in the wrong voice.

Renaming the engine's entity id keeps the fallback working. If the engine is deleted, a repair card, "a fallback engine is gone", names the speakers that lost it, so you can pick another one before the next outage.

A call the server answers but refuses (an unknown voice, for example) is an error either way: the fallback is for an outage, not for a wrong setting.

### Know when it happens

- **Repair card** under **Settings → System → Repairs**, naming the engine and why the server could not speak. It survives a restart.
- **Binary sensor** `binary_sensor.tonic_fallback_active` on the server device turns on. Its id follows the Home Assistant language it was created in (in Latvian `binary_sensor.tonic_rezerves_dzinejs_aktivs`), and a second server is named after its address, for example **Tonic (host:7788)**, so check it on the entity's settings.
- **Attributes** `fallback_active`, `last_fallback_at` and `last_fallback_reason` on the sensor and every speaker, plus `fallback_engine` on each speaker.

All of them clear as soon as the server speaks again, or when no speaker has a fallback engine any more. Home Assistant replays cached messages without asking the engine, so while the fallback is in use the integration tries a tiny synthesis once a minute. Messages Home Assistant cached while the fallback spoke are dropped then too, so they are spoken in the server's voice again; other engines' cache stays.

## Examples

Speak in another language, voice and speed than the speaker's defaults:

```yaml
action: tts.speak
target:
  entity_id: tts.tonic_narrator
data:
  media_player_entity_id: media_player.living_room
  message: Dinner is ready.
  language: en
  options:
    voice: F1
    speed: 1.2
```

The options are `voice`, `steps` (1-100) and `speed` (0.7-2.0). Audio comes as MP3 unless the call asks Home Assistant for another `preferred_format`.

Get a notification when the fallback has been in use for ten minutes:

```yaml
triggers:
  - trigger: state
    entity_id: binary_sensor.tonic_fallback_active # your sensor's id, see above
    to: "on"
    for: "00:10:00"
actions:
  - action: notify.notify
    data:
      message: The Tonic fallback voice has been in use for 10 minutes.
```

## Troubleshooting

- **"Could not reach the server"**: open `http://<server>:7788/v1/health` from another device. If it does not answer, the server is listening on `127.0.0.1` only; start it with `--host 0.0.0.0`.
- **A message still sounds like the fallback voice after the server is back**: Home Assistant caches spoken messages, including ones the fallback produced during the outage. The integration drops its speakers' cached messages within a minute of the server answering again. Run the `tts.clear_cache` action to clear it sooner, or send messages that must always use the server's voice with `cache: false`.
- **A long message stops mid-sentence**: the server gets the first 1200 characters only, and the log says so. Split longer texts into several messages.
- **A voice imported on the server is missing from the list**: voices are read from the server each time the **Add speaker** or **Edit** dialog opens, so reopen it.

## Development

```sh
python3.14 -m venv .venv
.venv/bin/pip install -r requirements_test.txt
.venv/bin/ruff check . && .venv/bin/ruff format --check .
.venv/bin/mypy custom_components/tonic_tts
.venv/bin/pytest --cov
```

To release, set `version` in `manifest.json`, add a matching section to [CHANGELOG.md](CHANGELOG.md) and push a tag with `v` and the same number (for example `v1.0.1`). The release workflow checks both and publishes the GitHub release with the changelog section as notes. A release created by hand on GitHub works too: the workflow then only runs the checks.

## License

MIT, see [LICENSE](LICENSE). Tonic TTS works with Supertonic, a model by Supertone Inc. "Supertonic" is used only to name the server this integration talks to; this project is not affiliated with or endorsed by Supertone Inc. or Home Assistant.
