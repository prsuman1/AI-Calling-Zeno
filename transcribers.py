"""Transcription backends.

Exports:
  transcribe(filepath, call_type, mode) -> TranscriptionResult

`combined`   — single OpenRouter call (audio-in model transcribes + analyses).
`assemblyai` — AssemblyAI Universal-2 transcribes, then OpenRouter analyses the transcript.
"""
from __future__ import annotations

import logging
import mimetypes
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

import assemblyai as aai
from tenacity import retry, stop_after_attempt, wait_exponential

from analyzer import analyse_audio, analyse_transcript

logger = logging.getLogger(__name__)

AUDIO_EXTENSIONS = {".mp3", ".wav", ".m4a", ".ogg", ".flac", ".aac", ".wma", ".webm", ".mp4", ".amr"}


@dataclass
class TranscriptionResult:
    transcript: str
    summary: str
    attributes: dict
    extracted: dict   # agent_name_ai, brand_mentioned, key_*_quote, business_observation
    story: dict       # flexible SUPER JSON
    duration_seconds: float
    model_used: str
    mode: str
    raw_response: str


def _guess_mime(filepath: Path) -> str:
    mime, _ = mimetypes.guess_type(str(filepath))
    if mime:
        return mime
    ext = filepath.suffix.lower().lstrip(".")
    return {
        "mp3": "audio/mpeg", "wav": "audio/wav", "m4a": "audio/mp4",
        "ogg": "audio/ogg", "flac": "audio/flac", "aac": "audio/aac",
        "webm": "audio/webm", "mp4": "audio/mp4", "amr": "audio/amr",
    }.get(ext, "audio/mpeg")


# ─── Combined mode (OpenRouter audio-in) ────────────────────────

def _transcribe_combined(filepath: Path, call_type: str) -> TranscriptionResult:
    audio = filepath.read_bytes()
    mime = _guess_mime(filepath)
    transcript, summary, attrs, extracted, story, raw, model_used = analyse_audio(
        audio, mime, call_type
    )
    return TranscriptionResult(
        transcript=transcript,
        summary=summary,
        attributes=attrs,
        extracted=extracted,
        story=story,
        duration_seconds=0.0,
        model_used=model_used,
        mode="combined",
        raw_response=raw,
    )


# ─── AssemblyAI mode ────────────────────────────────────────────

_ASSEMBLYAI_MODEL_MAP = {
    "universal-2": aai.SpeechModel.universal,
    "universal":   aai.SpeechModel.universal,
    "best":        aai.SpeechModel.best,
    "nano":        aai.SpeechModel.nano,
    "slam-1":      aai.SpeechModel.slam_1,
}


def _resolve_assemblyai_model():
    name = os.environ.get("ASSEMBLYAI_MODEL", "universal-2").strip().lower()
    if name in _ASSEMBLYAI_MODEL_MAP:
        return _ASSEMBLYAI_MODEL_MAP[name]
    logger.warning("Unknown ASSEMBLYAI_MODEL=%r; falling back to universal-2", name)
    return _ASSEMBLYAI_MODEL_MAP["universal-2"]


@retry(stop=stop_after_attempt(3), wait=wait_exponential(multiplier=2, min=2, max=30), reraise=True)
def _assemblyai_transcribe(filepath: Path) -> tuple[str, float]:
    key = os.environ.get("ASSEMBLYAI_API_KEY", "").strip()
    if not key:
        raise RuntimeError("ASSEMBLYAI_API_KEY is not set but TRANSCRIPTION_MODE=assemblyai")
    aai.settings.api_key = key
    model = _resolve_assemblyai_model()
    cfg = aai.TranscriptionConfig(
        speech_models=[model],
        speaker_labels=True,
    )
    logger.info("AssemblyAI transcribing %s with speech_models=[%s]", filepath.name, model.value)
    transcript = aai.Transcriber().transcribe(str(filepath), config=cfg)
    if transcript.status == aai.TranscriptStatus.error:
        raise RuntimeError(f"AssemblyAI error: {transcript.error}")
    if transcript.utterances:
        text = "\n".join(f"Speaker {u.speaker}: {u.text}" for u in transcript.utterances)
    else:
        text = transcript.text or ""
    return text, float(transcript.audio_duration or 0)


def _transcribe_assemblyai(filepath: Path, call_type: str) -> TranscriptionResult:
    text, duration = _assemblyai_transcribe(filepath)
    if not text.strip():
        raise RuntimeError("AssemblyAI returned empty transcript")
    summary, attrs, extracted, story, raw, analysis_model = analyse_transcript(text, call_type)
    aa_model = os.environ.get("ASSEMBLYAI_MODEL", "universal-2")
    model_used = f"assemblyai:{aa_model} + {analysis_model}"
    return TranscriptionResult(
        transcript=text,
        summary=summary,
        attributes=attrs,
        extracted=extracted,
        story=story,
        duration_seconds=duration,
        model_used=model_used,
        mode="assemblyai",
        raw_response=raw,
    )


# ─── Dispatcher ─────────────────────────────────────────────────

def transcribe(filepath: Path, call_type: str, mode: Optional[str] = None) -> TranscriptionResult:
    mode = (mode or os.environ.get("TRANSCRIPTION_MODE", "combined")).lower()
    if mode == "combined":
        return _transcribe_combined(filepath, call_type)
    if mode == "assemblyai":
        return _transcribe_assemblyai(filepath, call_type)
    raise ValueError(f"Unknown TRANSCRIPTION_MODE: {mode!r}")
