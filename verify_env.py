"""One-shot verification: .env loads, both OpenRouter keys work, AssemblyAI OK.

Run:  .venv/bin/python verify_env.py
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

from dotenv import load_dotenv

load_dotenv(Path(__file__).parent / ".env")


def mask(s: str, keep: int = 6) -> str:
    if not s:
        return "(empty)"
    return s[:keep] + "…" + s[-4:] if len(s) > keep + 4 else "(short)"


def check(name: str, ok: bool, detail: str = "") -> None:
    mark = "✓" if ok else "✗"
    print(f"  [{mark}] {name}" + (f"  — {detail}" if detail else ""))


print("=" * 60)
print("  Call Analyzer — environment verification")
print("=" * 60)

# ─── 1. Keys & models ─────────────────────────────────────────
print("\n[1] .env loaded?")
gemini_key = os.environ.get("OPENROUTER_API_KEY_GEMINI", "").strip()
sonnet_key = os.environ.get("OPENROUTER_API_KEY_SONNET", "").strip()
fallback_key = os.environ.get("OPENROUTER_API_KEY", "").strip()

check("OPENROUTER_API_KEY_GEMINI (for audio/Gemini)", bool(gemini_key),
      mask(gemini_key) if gemini_key else "MISSING")
check("OPENROUTER_API_KEY_SONNET (for analysis/Sonnet)", bool(sonnet_key),
      mask(sonnet_key) if sonnet_key else f"missing — will fall back to OPENROUTER_API_KEY")
check("OPENROUTER_API_KEY (fallback)", bool(fallback_key),
      mask(fallback_key) if fallback_key else "not set")

for k in ("OPENROUTER_MODEL", "OPENROUTER_ANALYSIS_MODEL", "ASSEMBLYAI_API_KEY", "ASSEMBLYAI_MODEL"):
    v = os.environ.get(k, "").strip()
    check(k, bool(v), mask(v) if v else "not set")

effective_sonnet_key = sonnet_key or fallback_key
effective_gemini_key = gemini_key or fallback_key
if not effective_gemini_key:
    print("\n⚠ No Gemini key resolvable — audio mode will fail")
if not effective_sonnet_key:
    print("⚠ No Sonnet key resolvable — analysis mode will fail")

# ─── 2. OpenRouter reachability — BOTH keys ───────────────────
print("\n[2] OpenRouter (one ping per key)")
try:
    from openai import OpenAI

    def ping(key: str, model: str, label: str) -> None:
        if not key:
            check(f"{label}", False, "no key configured")
            return
        try:
            client = OpenAI(base_url="https://openrouter.ai/api/v1", api_key=key)
            resp = client.chat.completions.create(
                model=model,
                messages=[{"role": "user", "content": "Reply with the single word: pong"}],
                max_tokens=5,
                temperature=0,
            )
            out = (resp.choices[0].message.content or "").strip()
            check(f"{label} = {model}", "pong" in out.lower(), f'reply="{out}"')
        except Exception as e:
            check(f"{label} = {model}", False, f"{type(e).__name__}: {e}")

    ping(effective_gemini_key, os.environ.get("OPENROUTER_MODEL", "google/gemini-2.5-flash"),
         "Gemini key → audio model")
    ping(effective_sonnet_key, os.environ.get("OPENROUTER_ANALYSIS_MODEL", "anthropic/claude-sonnet-4.5"),
         "Sonnet key → analysis model")
except Exception as e:
    check("OpenRouter client", False, f"{type(e).__name__}: {e}")

# ─── 3. AssemblyAI ────────────────────────────────────────────
print("\n[3] AssemblyAI")
try:
    import assemblyai as aai
    aai.settings.api_key = os.environ.get("ASSEMBLYAI_API_KEY", "")
    check("ASSEMBLYAI_API_KEY attached", bool(aai.settings.api_key))
    has_universal = hasattr(aai.SpeechModel, "universal")
    check("SDK has SpeechModel.universal (Universal-2)", has_universal)
except Exception as e:
    check("AssemblyAI SDK", False, f"{type(e).__name__}: {e}")

print("\n" + "=" * 60)
