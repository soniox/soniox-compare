from typing import AsyncIterator

from languages import get_provider_language
from providers.base import ProviderError, _require_env, _stream_post

# One catalog voice for every language: Fares speaks Saudi Najdi Arabic and
# English. Urdu uses Sarj's Urdu voice.
VOICES = {
    "ar": {"voice": "ars_fares", "dialect": "najdi"},
    "en": {"voice": "ars_fares", "language": "en"},
    "ur": {"voice": "ur_higgs_a", "language": "ur"},
}


async def generate(text: str, language: str) -> AsyncIterator[bytes]:
    api_key = _require_env("SARJ_TTS_API_KEY")

    sarj_language = get_provider_language(language, "sarj")
    if not sarj_language:
        raise ProviderError(f"Language {language} is not supported by Sarj TTS")

    return await _stream_post(
        "https://sarj-omni-tts.sarj.ai/v1/audio/speech",
        error_prefix="Sarj TTS error",
        headers={"Authorization": f"Bearer {api_key}"},
        json={
            "model": "sarj-tts",
            "input": text,
            "response_format": "mp3",
            **VOICES[sarj_language],
        },
    )
