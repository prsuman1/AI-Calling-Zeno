"""OpenRouter analysis client.

Exports:
  analyse_transcript(text, call_type, model=None)
      -> (summary, attributes, extracted, story, raw_response, model_used)

  analyse_audio(audio_bytes, mime_type, call_type, model=None)
      -> (transcript, summary, attributes, extracted, story, raw_response, model_used)

`analyse_audio` powers TRANSCRIPTION_MODE=combined (single OpenRouter call does
both transcription and analysis via an audio-input model like Gemini 2.5 Flash).
"""
from __future__ import annotations

import base64
import json
import logging
import os
import re
from typing import Optional, Tuple

from openai import OpenAI
from tenacity import retry, stop_after_attempt, wait_exponential, retry_if_exception_type

from prompts import EXTRACTED_FIELDS, analysis_prompt, combined_prompt, attrs_for

logger = logging.getLogger(__name__)

_OPENROUTER_URL = "https://openrouter.ai/api/v1"


def _pick_key(purpose: str) -> str:
    """Return the OpenRouter key to use for this purpose.

    purpose='audio'    → OPENROUTER_API_KEY_GEMINI, falls back to OPENROUTER_API_KEY
    purpose='analysis' → OPENROUTER_API_KEY_SONNET, falls back to OPENROUTER_API_KEY

    Two keys let you attribute spend per model on the OpenRouter dashboard.
    """
    specific_env = "OPENROUTER_API_KEY_GEMINI" if purpose == "audio" else "OPENROUTER_API_KEY_SONNET"
    key = os.environ.get(specific_env, "").strip() or os.environ.get("OPENROUTER_API_KEY", "").strip()
    if not key:
        raise RuntimeError(f"No OpenRouter key configured for purpose={purpose!r}. "
                           f"Set {specific_env} or OPENROUTER_API_KEY in .env.")
    return key


def _client(purpose: str) -> OpenAI:
    """Build an OpenAI-compatible client that points at OpenRouter, using the
    key appropriate for the given purpose ('audio' or 'analysis')."""
    api_key = _pick_key(purpose)
    headers = {}
    if site := os.environ.get("OPENROUTER_SITE_URL", "").strip():
        headers["HTTP-Referer"] = site
    if name := os.environ.get("OPENROUTER_APP_NAME", "").strip():
        headers["X-Title"] = name
    return OpenAI(base_url=_OPENROUTER_URL, api_key=api_key, default_headers=headers or None)


def _audio_model() -> str:
    return os.environ.get("OPENROUTER_MODEL", "google/gemini-2.5-flash").strip()


def _analysis_model() -> str:
    return (
        os.environ.get("OPENROUTER_ANALYSIS_MODEL", "").strip()
        or _audio_model()
    )


# ─── Robust JSON extraction ────────────────────────────────────

_FENCE_RE = re.compile(r"^```(?:json)?\s*|\s*```$", re.IGNORECASE | re.MULTILINE)


def _parse_json_loose(text: str) -> dict:
    """Extract a JSON object from a model response.

    Tolerates code fences, preamble, trailing text, AND truncated output
    (when the response hit max_tokens mid-JSON). For truncation, falls back
    to a regex scan that pulls out the main fields we need.
    """
    if not text:
        raise ValueError("empty response")
    cleaned = _FENCE_RE.sub("", text.strip()).strip()
    try:
        return json.loads(cleaned)
    except json.JSONDecodeError:
        pass
    start = cleaned.find("{")
    end = cleaned.rfind("}")
    if start != -1 and end > start:
        try:
            return json.loads(cleaned[start:end + 1])
        except json.JSONDecodeError:
            pass
    # Last resort: the response was truncated by max_tokens. Rescue as much
    # as we can — transcript + summary + extracted — so the row is still useful.
    return _rescue_truncated_json(cleaned)


_TRANSCRIPT_RE = re.compile(r'"transcript"\s*:\s*"((?:[^"\\]|\\.)*)"', re.DOTALL)
_SUMMARY_RE = re.compile(r'"summary"\s*:\s*"((?:[^"\\]|\\.)*)"', re.DOTALL)


def _rescue_truncated_json(text: str) -> dict:
    """Best-effort salvage from a cut-off JSON response.

    Returns a dict with whichever of {transcript, summary} we can recover,
    leaving attributes/extracted/story empty (the caller's normalisers fill
    them with 'Unknown'). Better than losing the row entirely.
    """
    out = {}
    m = _TRANSCRIPT_RE.search(text)
    if m:
        out["transcript"] = bytes(m.group(1), "utf-8").decode("unicode_escape", errors="replace")
    m = _SUMMARY_RE.search(text)
    if m:
        out["summary"] = bytes(m.group(1), "utf-8").decode("unicode_escape", errors="replace")
    if not out:
        raise ValueError(f"no JSON object found in response: {text[:200]}")
    logger.warning("response truncated — rescued %s", list(out.keys()))
    return out


def _normalise_attrs(attrs: dict, call_type: str) -> dict:
    expected = attrs_for(call_type)
    out = {}
    for k in expected:
        v = attrs.get(k, "Unknown")
        if v is None or v == "":
            v = "Unknown"
        out[k] = str(v) if not isinstance(v, str) else v
    return out


_EXTRACTED_MAX = {
    "agent_name_ai": 128,
    "brand_mentioned": 128,
    "key_customer_quote": 400,
    "key_agent_quote": 400,
    "business_observation": 500,
}


def _normalise_extracted(extracted: dict) -> dict:
    out = {}
    src = extracted or {}
    # Back-compat: prior prompts used "agent_name"; new prompts use "agent_name_ai".
    if "agent_name_ai" not in src and "agent_name" in src:
        src = {**src, "agent_name_ai": src.get("agent_name")}
    for k in EXTRACTED_FIELDS:
        v = src.get(k, "Unknown")
        if v is None or v == "":
            v = "Unknown"
        if not isinstance(v, str):
            v = str(v)
        v = v.strip()
        limit = _EXTRACTED_MAX.get(k, 500)
        if len(v) > limit:
            v = v[:limit].rstrip() + "…"
        out[k] = v
    return out


def _normalise_story(story) -> dict:
    """Story is a flexible dict. We only guarantee:
       - it IS a dict (if the model gave a list/string, wrap it)
       - nested values are JSON-serialisable
       - total serialised size < 900 KB (Redshift SUPER hard limit ~1 MB)
    """
    if not isinstance(story, dict):
        story = {"prose": str(story)} if story else {}
    try:
        serialised = json.dumps(story, ensure_ascii=False)
    except (TypeError, ValueError):
        # Fall back to string-coerced copy.
        serialised = json.dumps(
            {k: (v if isinstance(v, (str, int, float, bool, list, dict)) else str(v))
             for k, v in story.items()},
            ensure_ascii=False,
            default=str,
        )
        story = json.loads(serialised)
    if len(serialised.encode("utf-8")) > 900_000:
        logger.warning("story payload >900KB, truncating prose")
        story = {"headline": story.get("headline", "")[:200],
                 "prose": (story.get("prose") or "")[:8000],
                 "_truncated": True}
    return story


_SYSTEM = (
    "You are an expert transcript analyst for a healthcare/pharmacy call center. "
    "Return ONLY valid JSON. Do not wrap the JSON in code fences or any other text."
)


_retry = retry(
    stop=stop_after_attempt(3),
    wait=wait_exponential(multiplier=2, min=2, max=30),
    retry=retry_if_exception_type(Exception),
    reraise=True,
)


@_retry
def analyse_transcript(
    transcript: str, call_type: str, model: Optional[str] = None
) -> Tuple[str, dict, dict, dict, str, str]:
    """Analyse an existing transcript.

    Returns (summary, attributes, extracted, story, raw_response_text, model_used).
    """
    client = _client("analysis")
    model = (model or _analysis_model()).strip()
    prompt = analysis_prompt(call_type)
    messages = [
        {"role": "system", "content": _SYSTEM},
        {"role": "user", "content": f"## Transcript\n{transcript}\n\n## Instructions\n{prompt}\n\nRespond with JSON only."},
    ]
    resp = client.chat.completions.create(
        model=model,
        messages=messages,
        temperature=0.1,
        max_tokens=6144,
        response_format={"type": "json_object"},
    )
    text = resp.choices[0].message.content or ""
    data = _parse_json_loose(text)
    summary = str(data.get("summary", "")).strip()
    attrs = _normalise_attrs(data.get("attributes", {}) or {}, call_type)
    extracted = _normalise_extracted(data.get("extracted", {}) or {})
    story = _normalise_story(data.get("story", {}))
    return summary, attrs, extracted, story, text, model


@_retry
def analyse_audio(
    audio_bytes: bytes, mime_type: str, call_type: str, model: Optional[str] = None
) -> Tuple[str, str, dict, dict, dict, str, str]:
    """Combined mode: send audio directly; model transcribes + analyses.

    Returns (transcript, summary, attributes, extracted, story, raw_response_text, model_used).
    """
    client = _client("audio")
    model = (model or _audio_model()).strip()
    prompt = combined_prompt(call_type)
    b64 = base64.b64encode(audio_bytes).decode("ascii")
    data_url = f"data:{mime_type};base64,{b64}"

    messages = [
        {"role": "system", "content": _SYSTEM},
        {
            "role": "user",
            "content": [
                {"type": "text", "text": prompt + "\n\nRespond with JSON only."},
                {"type": "input_audio", "input_audio": {"data": b64, "format": _fmt_for_mime(mime_type)}},
            ],
        },
    ]
    try:
        resp = client.chat.completions.create(
            model=model,
            messages=messages,
            temperature=0.1,
            max_tokens=16384,
            response_format={"type": "json_object"},
        )
    except Exception as e:
        if "input_audio" in str(e) or "unsupported" in str(e).lower():
            logger.info("input_audio rejected, retrying with data-URL fallback")
            messages[1]["content"] = [
                {"type": "text", "text": prompt + "\n\nRespond with JSON only."},
                {"type": "image_url", "image_url": {"url": data_url}},
            ]
            resp = client.chat.completions.create(
                model=model,
                messages=messages,
                temperature=0.1,
                max_tokens=16384,
                response_format={"type": "json_object"},
            )
        else:
            raise

    text = resp.choices[0].message.content or ""
    data = _parse_json_loose(text)
    transcript = str(data.get("transcript", "")).strip()
    summary = str(data.get("summary", "")).strip()
    attrs = _normalise_attrs(data.get("attributes", {}) or {}, call_type)
    extracted = _normalise_extracted(data.get("extracted", {}) or {})
    story = _normalise_story(data.get("story", {}))
    return transcript, summary, attrs, extracted, story, text, model


def _fmt_for_mime(mime: str) -> str:
    mime = (mime or "").lower()
    if "mp3" in mime or "mpeg" in mime:
        return "mp3"
    if "wav" in mime:
        return "wav"
    if "ogg" in mime or "opus" in mime:
        return "ogg"
    if "flac" in mime:
        return "flac"
    if "m4a" in mime or "mp4" in mime or "aac" in mime:
        return "mp4"
    if "webm" in mime:
        return "webm"
    return "mp3"
