# Changelog

All notable changes to this project are documented here. The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and the project uses [Semantic Versioning](https://semver.org/).

## [1.3.0] - 2026-12-22

### Added

- **Servers with several engines** (Tonic Studio 1.5.0, Tonic Metal 0.2.0): OmniVoice and VoXtream voices work next to Supertonic, each with its own languages and quality range. Long messages on these voices get more than the usual 45 s before the fallback takes over. Older servers work as before.
- **Clear voice names** in the speaker form and in Assist: "Anna — your voice · OmniVoice", "M1 — Supertonic". Your own voices come first. Saved speakers keep their voice.
- A clear error when a voice's engine is turned off on the server.

### Changed

- New speakers use the server's own quality setting ("Server default") instead of 5 steps. Existing speakers keep theirs; choose Fast (5) for the old speed.

### Fixed

- Reloading or removing the integration, or deleting its last speaker, while the fallback is active no longer causes errors or loses the message.
- A message that switches to the fallback midway no longer has a break in the MP3 stream that some players refused.
- An unexpected answer from the server no longer breaks setup or the speaker form.

## [1.2.1] - 2026-12-05

### Changed

- A streamed answer starts speaking sooner when its first sentence is long: the first piece may now end at a comma, colon, semicolon or spaced dash (also " - ") once it is at least 15 characters long. Numbers such as "3,5" are never split, and later pieces still end at sentence ends.

## [1.2.0] - 2026-12-05

### Added

- Longer Assist answers from an AI conversation agent start speaking after the first sentence instead of when the whole answer is written. The rest is spoken in larger pieces, with the server's usual pause between them. If the server stops answering midway, the fallback speaks what is left. Messages that arrive whole, such as `tts.speak`, are spoken in one go as before.

## [1.1.0] - 2026-12-05

### Changed

- The server is asked for MP3 instead of WAV: about five times smaller and no slower to make, and Home Assistant no longer converts it. A satellite that asks for another format, such as WAV or FLAC, still gets lossless WAV from the server. A server that only answers WAV keeps working.
- Quality is picked from Fast (5 steps), Balanced (10) or Best (20) instead of a 1-100 slider; any other step count can still be typed. New speakers start on Fast, which is ready in about half the time of the old default of 10 steps; existing speakers keep their setting.

## [1.0.0] - 2026-11-28

First release.

### Added

- A server as a config entry, set up in the UI: server URL, then the first speaker.
- Speakers: each is a voice with its own name, default language, quality steps and speed, and its own `tts.*` entity. Add and edit them from the integration page.
- A preview player in the setup and speaker dialogs: hear the voice, language and speed before saving.
- All 31 Supertonic 3 languages, for messages of up to 1200 characters. Voices are read from the server, built-in and imported, and can be overridden per call together with steps and speed.
- An optional fallback engine per speaker: any other `tts.*` entity, speaking a language matching the speaker's (suggested in the flow), for when the server does not answer.
- While the fallback is in use: a persistent repair card, a "Fallback active" binary sensor and state attributes on every entity. The server is tried again every minute, so they clear even when only cached messages are played.
- A repair card when a speaker's fallback engine is deleted. The engine is kept by its registry id, so renaming it does not break the fallback.
- Server URL editable under **Reconfigure** without re-adding anything.
- Brand icon and logo.

[1.3.0]: https://github.com/gatisr/ha-tonic-tts/releases/tag/v1.3.0
[1.2.1]: https://github.com/gatisr/ha-tonic-tts/releases/tag/v1.2.1
[1.2.0]: https://github.com/gatisr/ha-tonic-tts/releases/tag/v1.2.0
[1.1.0]: https://github.com/gatisr/ha-tonic-tts/releases/tag/v1.1.0
[1.0.0]: https://github.com/gatisr/ha-tonic-tts/releases/tag/v1.0.0
