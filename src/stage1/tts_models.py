"""Model catalog for OpenRouter speech synthesis."""

from dataclasses import dataclass

from .config import DEFAULT_OPENROUTER_TTS_MODEL


@dataclass(frozen=True)
class SpeechModel:
    label: str
    style: str
    voice_suffix: str = ""
    preset_voice: str = ""
    response_format: str = "pcm"
    sample_rate: int | None = None


OPENROUTER_TTS_MODELS = {
    DEFAULT_OPENROUTER_TTS_MODEL: SpeechModel("MAI-Voice-2.1", "azure", "MAI-Voice-2.1"),
    "microsoft/mai-voice-2.1-flash": SpeechModel(
        "MAI-Voice-2.1-Flash", "azure", "MAI-Voice-2.1-Flash"
    ),
    "google/gemini-3.8-flash-tts": SpeechModel("Gemini 3.8 Flash TTS", "instructions"),
    "google/gemini-3.8-flash-lite-tts": SpeechModel("Gemini 3.8 Flash Lite TTS", "instructions"),
    "qwen/qwen-audio-3.1-tts-flash": SpeechModel(
        "Qwen-Audio-3.1-TTS Flash",
        "instructions",
        preset_voice="qwen-audio-3.1-tts-flash-veter_ru",
        response_format="mp3",
    ),
    "heygen/heygen-voice-1-turbo": SpeechModel(
        "HeyGen Voice Turbo", "tags", preset_voice="nadine", sample_rate=44100
    ),
    "heygen/heygen-voice-1-turbo:free": SpeechModel(
        "HeyGen Voice Turbo (free)", "tags", preset_voice="nadine", sample_rate=44100
    ),
}
OPENROUTER_TTS_MODEL_ALIASES = {
    "microsoft/mai-voice-2": DEFAULT_OPENROUTER_TTS_MODEL,
    "google/gemini-3.1-flash-tts-preview": "google/gemini-3.8-flash-tts",
}


def normalize_openrouter_tts_model(raw: str | None, default_model: str) -> str:
    model = str(raw or default_model or DEFAULT_OPENROUTER_TTS_MODEL).strip().lower()
    model = OPENROUTER_TTS_MODEL_ALIASES.get(model, model)
    if model not in OPENROUTER_TTS_MODELS:
        allowed = ", ".join(sorted(OPENROUTER_TTS_MODELS))
        raise ValueError(f"Unsupported OpenRouter TTS model {model!r}; choose one of: {allowed}")
    return model
