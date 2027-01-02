"""TTS adapter for Google Cloud Text-to-Speech (POST /v1/text:synthesize). Plain HTTP: no vendor SDK.

- **Text.** Sent as plain `input.text`, unchanged: never SSML, never split or shortened. Subtitles come from the same
  text, so they match what is spoken. A text over Google's 5,000-byte request limit is refused before it is sent.
- **Voice.** The voice and its locale are always named, so Google never picks one. Only configured Standard voices are
  offered (app/config/google.py): the configured price is the price of a Standard character.
- **Audio.** LINEAR16, which Google returns as a WAV file. Its duration, rate and channels are measured from the bytes,
  and the presentation timeline uses the measured duration.
- **Usage.** Google reports none. It bills every character of the text, spaces and line breaks included and a multibyte
  character once, which is `len(text)`.
- **Sign-in.** Each request carries a token this process signs with the service account's key for this API alone
  (https://google.aip.dev/auth/4111). The key itself is never sent, and nothing else is called to sign in. The
  endpoint is fixed: TTS_BASE_URL belongs to the OpenAI adapter and must never receive this token.
"""

from __future__ import annotations

import base64
import binascii
import time
from collections.abc import Callable, Sequence
from typing import ClassVar

from app.config.google import (
    CREDENTIALS_VAR,
    DEFAULT_VOICES,
    GOOGLE_SAMPLE_RATES,
    ServiceAccount,
    voice_language,
    voice_locale,
)
from app.config.routing import ConfigError
from app.observability.redaction import register_secret
from app.providers.core.errors import ProviderAuthenticationError, ProviderInvalidRequest, ProviderResponseError
from app.providers.core.http import HttpClient
from app.providers.tts.base import ProviderSpeechRequest, SynthesizedSpeech, TTSProvider
from app.schemas.audio import AUDIO_MEDIA_TYPES, TTSUsage, Voice
from app.utils.audio import AudioProbeError, probe_audio

BASE_URL = "https://texttospeech.googleapis.com/v1"
AUDIENCE = "https://texttospeech.googleapis.com/"
MODEL = "standard"  # Google bills by voice type; the ledger records it as the model
MAX_TEXT_BYTES = 5000
SPEED_RANGE = (0.25, 2.0)
PITCH_RANGE = (-20.0, 20.0)
DEFAULT_SAMPLE_RATE = 24000
TOKEN_SECONDS = 3600  # the lifetime Google requires
TOKEN_MARGIN_SECONDS = 300


class ServiceAccountTokens:
    """Signs the bearer token and keeps it until shortly before it expires."""

    def __init__(self, account: ServiceAccount, *, clock: Callable[[], float] = time.time) -> None:
        try:
            from cryptography.hazmat.primitives.serialization import load_pem_private_key
        except ImportError as exc:  # pragma: no cover - depends on the installed extras
            raise ConfigError("the Google speech provider needs the provider extras: "
                              "pip install -e \".[providers]\"") from exc
        try:
            self._key = load_pem_private_key(account.private_key.encode("utf-8"), password=None)
        except Exception:  # noqa: BLE001 - the library's message could quote the key
            raise ConfigError(f"{CREDENTIALS_VAR}: its \"private_key\" is not a readable PEM private key") from None
        self._email, self._key_id, self._clock = account.client_email, account.private_key_id, clock
        self._token, self._expires = "", 0.0

    def __repr__(self) -> str:
        return "ServiceAccountTokens(***)"

    def token(self) -> str:
        now = self._clock()
        if not self._token or now >= self._expires - TOKEN_MARGIN_SECONDS:
            import jwt

            issued = int(now)
            claims = {"iss": self._email, "sub": self._email, "aud": AUDIENCE, "iat": issued,
                      "exp": issued + TOKEN_SECONDS}
            self._token = jwt.encode(claims, self._key, algorithm="RS256", headers={"kid": self._key_id})
            self._expires = issued + TOKEN_SECONDS
            register_secret(self._token)
        return self._token

    def forget(self) -> None:
        self._token = ""


class GoogleTTSProvider(TTSProvider):
    name = "google"
    model = MODEL
    requires_network: ClassVar[bool] = True
    formats = frozenset({"wav"})
    supports_speaking_rate = True
    supports_pitch = True
    supports_sample_rate = True

    def __init__(self, http: HttpClient, tokens: ServiceAccountTokens, *,
                 voices: Sequence[str] = DEFAULT_VOICES) -> None:
        self._http = http
        self._tokens = tokens
        self._voices: dict[str, str] = {}  # voice id -> language, the default voice first
        for voice in voices:
            language = voice_language(voice)
            if language is None:
                raise ConfigError(f"'{voice}' is not a Google Standard voice name (such as {DEFAULT_VOICES[0]})")
            self._voices[voice] = language
        if not self._voices:
            raise ConfigError("the Google speech provider needs at least one voice")

    def configuration(self) -> dict:
        return {"base_url": self._http.base_url, "model": self.model, "voices": list(self._voices),
                "output": "wav (LINEAR16)"}

    async def _request(self, method: str, path: str, **kwargs):
        try:
            return await self._http.request(method, path, headers={"Authorization": f"Bearer {self._tokens.token()}"},
                                            **kwargs)
        except ProviderAuthenticationError:
            self._tokens.forget()
            raise

    async def probe(self) -> str:
        """Signs in and checks that Google offers every configured voice. Listing voices is not billed."""
        response = (await self._request("GET", "/voices")).json()
        listed = response.get("voices")
        offered = {v.get("name") for v in listed if isinstance(v, dict)} if isinstance(listed, list) else set()
        missing = [v for v in self._voices if v not in offered]
        if missing:
            raise ProviderInvalidRequest(f"Google does not offer the configured voice(s) {', '.join(missing)}",
                                         provider=self.name)
        return "network"

    async def voices(self) -> list[Voice]:
        return [Voice(voice_id=voice, language=language, display_name=f"Google {voice}", provider=self.name,
                      metadata={"voice_type": "Standard"}) for voice, language in self._voices.items()]

    def _refuse(self, message: str) -> ProviderInvalidRequest:
        return ProviderInvalidRequest(message, provider=self.name)

    async def synthesize(self, request: ProviderSpeechRequest) -> SynthesizedSpeech:
        voice = next((v for v in await self.voices() if v.voice_id == request.voice_id), None)
        if voice is None:
            raise self._refuse(f"unknown voice '{request.voice_id}'")
        if not voice.supports(request.language):
            raise self._refuse(f"voice '{voice.voice_id}' does not speak {request.language}")
        if request.format not in self.formats:
            raise self._refuse(f"format '{request.format}' is not supported")
        speed = 1.0 if request.speaking_rate is None else request.speaking_rate
        if not SPEED_RANGE[0] <= speed <= SPEED_RANGE[1]:
            raise self._refuse(f"speaking rate {speed} outside {SPEED_RANGE}")
        if request.pitch is not None and not PITCH_RANGE[0] <= request.pitch <= PITCH_RANGE[1]:
            raise self._refuse(f"pitch {request.pitch} outside {PITCH_RANGE}")
        rate = DEFAULT_SAMPLE_RATE if request.sample_rate is None else request.sample_rate
        if rate not in GOOGLE_SAMPLE_RATES:
            raise self._refuse(f"sample rate {rate} is not supported")
        size = len(request.text.encode("utf-8"))
        if size > MAX_TEXT_BYTES:
            raise self._refuse(f"the text is {size} bytes, over Google's {MAX_TEXT_BYTES}-byte limit per request; "
                               "lower TA_AUDIO_MAX_WORDS_PER_SEGMENT")
        audio = {"audioEncoding": "LINEAR16", "sampleRateHertz": rate, "speakingRate": speed}
        if request.pitch is not None:
            audio["pitch"] = request.pitch
        response = await self._request("POST", "/text:synthesize", json_body={
            "input": {"text": request.text},
            "voice": {"languageCode": voice_locale(voice.voice_id), "name": voice.voice_id},
            "audioConfig": audio})
        content = self._audio(response.json(), rate)
        probe = probe_audio(content)
        return SynthesizedSpeech(
            content=content, format="wav", media_type=AUDIO_MEDIA_TYPES["wav"], model=self.model,
            sample_rate=probe.sample_rate, channels=probe.channels, duration=probe.duration,
            usage=TTSUsage(requests=1, characters=len(request.text), seconds=round(probe.duration, 6)),
            metadata={"vendor_request_id": response.vendor_request_id, "language_code": voice_locale(voice.voice_id),
                      "voice_type": "Standard"},
        )

    def _audio(self, body: dict, rate: int) -> bytes:
        """The WAV file in the answer. An answer without a complete one raises ProviderResponseError, which the
        ledger charges in full: Google did the work."""
        def unusable(why: str) -> ProviderResponseError:
            return ProviderResponseError(f"{self.name}: {why}", provider=self.name)

        encoded = body.get("audioContent")
        if not isinstance(encoded, str) or not encoded:
            raise unusable("the response has no audioContent")
        try:
            content = base64.b64decode(encoded, validate=True)
            probe = probe_audio(content)
        except (binascii.Error, ValueError, AudioProbeError) as exc:
            raise unusable(f"the audio is not a complete WAV file ({type(exc).__name__})") from None
        if probe.frames == 0 or probe.sample_width != 2 or probe.sample_rate != rate:
            raise unusable(f"the audio is not 16-bit speech at {rate} Hz")
        return content
