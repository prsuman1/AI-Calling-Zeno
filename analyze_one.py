"""Analyze a single audio file or URL end-to-end. No Redshift writes.

Usage:
    python analyze_one.py <local.mp3|http(s)://url> [inbound|outbound] [combined|assemblyai]

Defaults:
    call_type = inbound
    mode      = value of TRANSCRIPTION_MODE in .env, else 'combined'
"""
from __future__ import annotations

import json
import logging
import sys
import tempfile
import uuid
from pathlib import Path

from dotenv import load_dotenv

load_dotenv(Path(__file__).parent / ".env")

from pipeline import download_audio, fmt_duration  # noqa: E402
from transcribers import transcribe  # noqa: E402

logging.basicConfig(
    level="INFO",
    format="%(asctime)s  %(levelname)-7s  %(name)s  %(message)s",
    datefmt="%H:%M:%S",
)


def _resolve(arg: str) -> Path:
    if arg.startswith(("http://", "https://")):
        tmp = Path(tempfile.gettempdir()) / f"call-analyzer-one-{uuid.uuid4().hex[:8]}"
        return download_audio(arg, tmp)
    p = Path(arg).expanduser().resolve()
    if not p.is_file():
        print(f"file not found: {p}", file=sys.stderr)
        sys.exit(1)
    return p


def main() -> int:
    if len(sys.argv) < 2:
        print(__doc__)
        return 2

    src = sys.argv[1]
    call_type = (sys.argv[2] if len(sys.argv) > 2 else "inbound").lower()
    mode = (sys.argv[3] if len(sys.argv) > 3 else "").lower() or None

    if call_type not in ("inbound", "outbound"):
        print(f"call_type must be inbound or outbound, got {call_type!r}", file=sys.stderr)
        return 1

    path = _resolve(src)
    size_mb = round(path.stat().st_size / (1024 * 1024), 2)

    print("=" * 70)
    print(f"Source       : {src}")
    print(f"Local path   : {path}")
    print(f"Size         : {size_mb} MB")
    print(f"Call type    : {call_type}")
    print(f"Mode         : {mode or '(from env)'}")
    print("=" * 70)
    print()
    print(">> Transcribing + analyzing …")

    result = transcribe(path, call_type, mode=mode)

    metadata = {
        "source": src,
        "duration_seconds": int(result.duration_seconds),
        "duration_formatted": fmt_duration(result.duration_seconds),
        "word_count": len(result.transcript.split()),
        "transcription_mode": result.mode,
        "model_used": result.model_used,
    }

    print()
    print("── METADATA ────────────────────────────────────────────────────────")
    for k, v in metadata.items():
        print(f"  {k:<20}: {v}")

    print()
    print("── EXTRACTED (named entities + quotes + interpretation) ────────────")
    for k, v in (result.extracted or {}).items():
        print(f"  {k:<22}: {v}")

    print()
    print("── SUMMARY ─────────────────────────────────────────────────────────")
    print(result.summary or "(no summary)")

    print()
    print("── STORY (flexible JSON) ───────────────────────────────────────────")
    print(json.dumps(result.story or {}, indent=2, ensure_ascii=False))

    print()
    print("── ATTRIBUTES ──────────────────────────────────────────────────────")
    for k, v in result.attributes.items():
        print(f"  {k:<32}: {v}")

    print()
    print("── TRANSCRIPT ──────────────────────────────────────────────────────")
    print(result.transcript or "(empty)")
    print()

    print("── FULL JSON ───────────────────────────────────────────────────────")
    print(json.dumps({
        "metadata": metadata,
        "summary": result.summary,
        "extracted": result.extracted,
        "story": result.story,
        "attributes": result.attributes,
        "transcript": result.transcript,
    }, indent=2, ensure_ascii=False))

    print()
    print("NOTE: nothing was written to Redshift (dry-run).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
