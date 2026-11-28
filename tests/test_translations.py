"""Every translation must cover the same strings as English."""

from __future__ import annotations

import json
from pathlib import Path
import re
from typing import Any

import pytest

from custom_components.tonic_tts.const import SUPPORTED_LANGUAGES
from custom_components.tonic_tts.preview import SAMPLES

TRANSLATIONS = Path(__file__).parents[1] / "custom_components/tonic_tts/translations"


def _strings(data: dict[str, Any], prefix: str = "") -> dict[str, str]:
    strings: dict[str, str] = {}
    for key, value in data.items():
        path = f"{prefix}.{key}" if prefix else key
        strings |= _strings(value, path) if isinstance(value, dict) else {path: value}
    return strings


@pytest.mark.parametrize(
    "path", [p for p in TRANSLATIONS.glob("*.json") if p.name != "en.json"]
)
def test_same_strings_as_english(path: Path) -> None:
    """A missing key shows the raw key, an extra one is dead text, a lost placeholder is lost data."""
    english = _strings(json.loads((TRANSLATIONS / "en.json").read_text()))
    other = _strings(json.loads(path.read_text()))
    assert other.keys() == english.keys()
    for key, text in english.items():
        assert set(re.findall(r"{(\w+)}", other[key])) == set(
            re.findall(r"{(\w+)}", text)
        ), key


def test_preview_sample_for_every_language() -> None:
    """A language without a sample would silently preview in English."""
    assert set(SAMPLES) == set(SUPPORTED_LANGUAGES)
