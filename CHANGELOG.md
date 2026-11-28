# Changelog

All notable changes to this project are documented here. The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and the project uses [Semantic Versioning](https://semver.org/).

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

[1.0.0]: https://github.com/gatisr/ha-tonic-tts/releases/tag/1.0.0
