"""The Google Cloud service account that the speech adapter signs in with (app/providers/tts/google.py).

GOOGLE_TTS_CREDENTIALS holds the service account's JSON key; in a deployment GOOGLE_TTS_CREDENTIALS_FILE names the
mounted secret file instead (app/config/secrets.py). Messages from here name the missing field, never a value.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field

from app.config.routing import ConfigError

CREDENTIALS_VAR = "GOOGLE_TTS_CREDENTIALS"
# The pilot's Standard voices: Spanish as spoken in Spain, the default voice first, and one English voice, since lessons
# are also taught in English.
DEFAULT_VOICES = ("es-ES-Standard-E", "es-ES-Standard-F", "es-ES-Standard-G", "es-ES-Standard-H", "en-US-Standard-C")
# Google prices each voice type differently and GOOGLE_TTS_PRICE_PER_MCHAR is one price, so only Standard voices are
# accepted: a WaveNet, Neural2, Studio or Chirp voice would be billed above its reservation.
STANDARD_VOICE = re.compile(r"^([a-z]{2,3}-[A-Z]{2})-Standard-[A-Z]$")
# The sample rates the adapter asks Google for.
GOOGLE_SAMPLE_RATES = (8000, 16000, 22050, 24000, 44100, 48000)


@dataclass(frozen=True)
class ServiceAccount:
    client_email: str
    private_key_id: str
    private_key: str = field(repr=False)


def parse_service_account(raw: str) -> ServiceAccount:
    try:
        data = json.loads(raw)
    except ValueError:
        raise ConfigError(f"{CREDENTIALS_VAR} is not valid JSON: it must hold the service account's JSON key") from None
    if not isinstance(data, dict) or data.get("type") != "service_account":
        raise ConfigError(f"{CREDENTIALS_VAR} is not a service account key (its \"type\" must be \"service_account\")")
    values = {}
    for name in ("client_email", "private_key_id", "private_key"):
        value = data.get(name)
        if not isinstance(value, str) or not value.strip():
            raise ConfigError(f"{CREDENTIALS_VAR} has no \"{name}\"")
        values[name] = value
    return ServiceAccount(**values)


def credential_secrets(raw: str) -> list[str]:
    """Every form of the credential to redact from text: the JSON, the private key, and each line of it (a log can
    hold the key with its line breaks escaped, or only a part)."""
    found = [raw]
    try:
        key = parse_service_account(raw).private_key
    except ConfigError:
        return found
    return [*found, key, *(line for line in key.splitlines() if line and not line.startswith("-----"))]


def voice_locale(voice_id: str) -> str | None:
    """Google's locale of a Standard voice (`es-ES-Standard-E`: `es-ES`); None for any other name."""
    match = STANDARD_VOICE.match(voice_id)
    return match.group(1) if match else None


def voice_language(voice_id: str) -> str | None:
    """The language tag lessons use for what the voice speaks: Google's locale, but `zh` for Mandarin (`cmn-CN`)."""
    locale = voice_locale(voice_id)
    return "zh" + locale.removeprefix("cmn") if locale and locale.startswith("cmn-") else locale
