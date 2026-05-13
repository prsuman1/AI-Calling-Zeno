"""CSV-driven job that runs BOTH pipelines on every row and writes 2 CSVs.

No Redshift, no global cache. Outputs land in ./jobs/<job_id>/ for download.

Per row:
  1. Download the recording URL to a temp file.
  2. Run combined mode (Gemini audio via OpenRouter).
  3. Run assemblyai mode (AssemblyAI Universal-2 + OpenRouter Sonnet).
  4. Flatten each result into the shared CSV row shape.
  5. Append to the job's two CSVs.
  6. Delete the temp audio.

UI calls run_job(csv_path, max_rows=...) and streams progress via SSE.
"""
from __future__ import annotations

import csv
import hashlib
import json
import logging
import os
import queue
import shutil
import tempfile
import threading
import traceback
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional
from urllib.parse import urlparse

import requests
from tenacity import retry, stop_after_attempt, wait_exponential

from csv_ingest import filterable, parse_csv, parse_duration_seconds
from prompts import INBOUND_ATTRS, OUTBOUND_ATTRS
from transcribers import transcribe

logger = logging.getLogger(__name__)

TMP_ROOT = Path(tempfile.gettempdir()) / "call-analyzer"
TMP_ROOT.mkdir(parents=True, exist_ok=True)

JOBS_DIR = Path(__file__).parent / "jobs"
JOBS_DIR.mkdir(parents=True, exist_ok=True)

# Shared CSV schema for both output files (combined + assemblyai) so rows align.
_UNIQUE_ATTRS = list(dict.fromkeys(INBOUND_ATTRS + OUTBOUND_ATTRS))

CSV_META_COLS = [
    "call_uuid", "date_time", "customer_name", "customer_number",
    "agent_name_csv", "call_type", "duration_csv", "disposition",
    "recording_url",
]

AI_COLS = [
    "transcription_mode", "model_used",
    "agent_name_ai", "brand_mentioned",
    "key_customer_quote", "key_agent_quote", "business_observation",
    "summary", "word_count", "duration_seconds_ai",
    "story_json",
    "processing_error",
    "transcript",
]

OUTPUT_COLUMNS = CSV_META_COLS + AI_COLS + _UNIQUE_ATTRS


# ─── Helpers ─────────────────────────────────────────────────────

def fmt_duration(seconds: float) -> str:
    if not seconds or seconds <= 0:
        return "0s"
    s = int(seconds)
    m, s = s // 60, s % 60
    return f"{m}m {s}s" if m else f"{s}s"


@retry(stop=stop_after_attempt(3), wait=wait_exponential(multiplier=2, min=2, max=15), reraise=True)
def download_audio(url: str, dest_dir: Path) -> Path:
    dest_dir.mkdir(parents=True, exist_ok=True)
    parsed = urlparse(url)
    name = Path(parsed.path).name or f"download_{uuid.uuid4().hex[:8]}.mp3"
    dest = dest_dir / name
    timeout = int(os.environ.get("DOWNLOAD_TIMEOUT_SECONDS", "60"))
    max_mb = float(os.environ.get("MAX_FILE_SIZE_MB", "200"))
    max_bytes = int(max_mb * 1024 * 1024)
    with requests.get(url, stream=True, timeout=timeout) as r:
        r.raise_for_status()
        written = 0
        with open(dest, "wb") as f:
            for chunk in r.iter_content(chunk_size=64 * 1024):
                if not chunk:
                    continue
                written += len(chunk)
                if written > max_bytes:
                    raise RuntimeError(f"download exceeded {max_mb}MB cap")
                f.write(chunk)
    return dest


def _build_output_row(csv_row: dict, result, error: Optional[str]) -> dict:
    row = {c: "" for c in OUTPUT_COLUMNS}
    row["call_uuid"] = csv_row.get("call_uuid", "")
    row["date_time"] = csv_row.get("date_time", "")
    row["customer_name"] = csv_row.get("customer_name", "")
    row["customer_number"] = csv_row.get("customer_number", "")
    row["agent_name_csv"] = csv_row.get("agent_name", "")
    row["call_type"] = csv_row.get("call_type", "")
    row["duration_csv"] = csv_row.get("duration", "")
    row["disposition"] = csv_row.get("disposition", "")
    row["recording_url"] = csv_row.get("recording_url", "")

    if result is None:
        row["processing_error"] = (error or "unknown error")[:500]
        return row

    row["transcription_mode"] = result.mode
    row["model_used"] = result.model_used
    for k, v in (result.extracted or {}).items():
        row[k] = v
    row["summary"] = result.summary or ""
    row["word_count"] = len(result.transcript.split()) if result.transcript else 0
    row["duration_seconds_ai"] = int(result.duration_seconds or 0)
    row["story_json"] = json.dumps(result.story or {}, ensure_ascii=False)
    row["transcript"] = result.transcript or ""
    for k, v in (result.attributes or {}).items():
        row[k] = v
    return row


# ─── Job orchestration ──────────────────────────────────────────

@dataclass
class JobHandle:
    id: str
    events: "queue.Queue[dict]" = field(default_factory=queue.Queue)
    done: bool = False
    output_dir: Optional[Path] = None


_JOBS: dict[str, JobHandle] = {}
_JOBS_LOCK = threading.Lock()


def _emit(job: JobHandle, **kwargs) -> None:
    job.events.put(kwargs)


class _CsvWriter:
    """Thread-safe append-only CSV writer (header written on open)."""
    def __init__(self, path: Path):
        self.path = path
        self._lock = threading.Lock()
        self._fh = open(path, "w", encoding="utf-8", newline="")
        self._writer = csv.DictWriter(self._fh, fieldnames=OUTPUT_COLUMNS, extrasaction="ignore")
        self._writer.writeheader()
        self._fh.flush()

    def append(self, row: dict) -> None:
        with self._lock:
            self._writer.writerow(row)
            self._fh.flush()

    def close(self) -> None:
        with self._lock:
            try:
                self._fh.close()
            except Exception:
                pass


def _enabled_modes() -> set[str]:
    raw = os.environ.get("RUN_MODES", "combined,assemblyai")
    modes = {m.strip().lower() for m in raw.split(",") if m.strip()}
    valid = {"combined", "assemblyai"}
    bad = modes - valid
    if bad:
        logger.warning("ignoring unknown RUN_MODES values: %s", bad)
        modes &= valid
    if not modes:
        logger.warning("RUN_MODES resolved to empty set; defaulting to all")
        modes = valid
    return modes


def _worker(
    job: JobHandle,
    csv_path: Path,
    only_connected: bool,
    max_rows: Optional[int],
) -> None:
    out_dir = JOBS_DIR / job.id
    out_dir.mkdir(parents=True, exist_ok=True)
    job.output_dir = out_dir
    enabled = _enabled_modes()
    combined_writer = _CsvWriter(out_dir / "combined.csv") if "combined" in enabled else None
    assemblyai_writer = _CsvWriter(out_dir / "assemblyai.csv") if "assemblyai" in enabled else None

    try:
        rows, warnings = parse_csv(csv_path)
        for w in warnings:
            _emit(job, type="warning", message=w)

        rows = filterable(rows, only_connected=only_connected, only_with_recording=True)
        if max_rows:
            rows = rows[:max_rows]

        total = len(rows)
        inbound = sum(1 for r in rows if r.get("call_type") == "inbound")
        outbound = sum(1 for r in rows if r.get("call_type") == "outbound")
        min_secs = int(os.environ.get("MIN_CONVERSATION_SECONDS", "30"))
        _emit(
            job, type="start",
            total=total, inbound=inbound, outbound=outbound,
            min_seconds=min_secs,
            modes=sorted(enabled),
        )

        if total == 0:
            _emit(job, type="done", total=0, ok_combined=0, ok_assemblyai=0, skipped=0,
                  combined_csv="combined.csv", assemblyai_csv="assemblyai.csv")
            return

        # Shared mutable counters guarded by a lock (ThreadPoolExecutor safety)
        counters = {"ok_combined": 0, "ok_assemblyai": 0, "skipped": 0, "processed": 0}
        counters_lock = threading.Lock()

        def _process_row(i: int, csv_row: dict) -> None:
            uuid_ = csv_row.get("call_uuid", "")
            url = csv_row.get("recording_url", "")
            call_type = csv_row.get("call_type", "inbound")
            dur_sec = parse_duration_seconds(csv_row.get("duration", ""))

            _emit(
                job, type="row_start",
                index=i, total=total,
                call_uuid=uuid_,
                customer=csv_row.get("customer_name"),
                customer_number=csv_row.get("customer_number"),
                agent=csv_row.get("agent_name"),
                call_type=call_type,
                duration_seconds=dur_sec,
            )

            # ─── Skip short calls BEFORE any download/API work ──────────
            if dur_sec < min_secs:
                err = f"skipped: conversation duration {dur_sec}s < {min_secs}s threshold"
                if combined_writer:
                    combined_writer.append(_build_output_row(csv_row, None, err))
                if assemblyai_writer:
                    assemblyai_writer.append(_build_output_row(csv_row, None, err))
                with counters_lock:
                    counters["skipped"] += 1
                    counters["processed"] += 1
                    progress = f'{counters["processed"]}/{total}'
                _emit(
                    job, type="row_done",
                    index=i, total=total, call_uuid=uuid_,
                    progress=progress,
                    skipped=True,
                    reason=err,
                    duration_seconds=dur_sec,
                )
                return

            job_tmp = TMP_ROOT / job.id / hashlib.sha1(uuid_.encode()).hexdigest()[:12]
            audio_path: Optional[Path] = None
            try:
                try:
                    audio_path = download_audio(url, job_tmp)
                except Exception as e:
                    err = f"download failed: {e}"
                    if combined_writer:
                        combined_writer.append(_build_output_row(csv_row, None, err))
                    if assemblyai_writer:
                        assemblyai_writer.append(_build_output_row(csv_row, None, err))
                    with counters_lock:
                        counters["processed"] += 1
                        progress = f'{counters["processed"]}/{total}'
                    _emit(
                        job, type="row_done",
                        index=i, total=total, call_uuid=uuid_,
                        progress=progress,
                        combined_ok=False if combined_writer else None,
                        assemblyai_ok=False if assemblyai_writer else None,
                        combined_error=err, assemblyai_error=err,
                    )
                    return

                combined_ok = combined_error = combined_summary = None
                assemblyai_ok = assemblyai_error = assemblyai_summary = None

                # combined mode (Gemini, key: GEMINI) — only if enabled
                if combined_writer:
                    try:
                        r_combined = transcribe(audio_path, call_type, mode="combined")
                        combined_writer.append(_build_output_row(csv_row, r_combined, None))
                        with counters_lock:
                            counters["ok_combined"] += 1
                        combined_ok, combined_error = True, None
                        combined_summary = (r_combined.summary or "")[:180]
                    except Exception as e:
                        logger.exception("combined failed for %s", uuid_)
                        combined_writer.append(_build_output_row(csv_row, None, str(e)))
                        combined_ok, combined_error = False, str(e)[:200]
                        combined_summary = ""

                # assemblyai mode (AssemblyAI + Sonnet, key: SONNET) — only if enabled
                if assemblyai_writer:
                    try:
                        r_aa = transcribe(audio_path, call_type, mode="assemblyai")
                        assemblyai_writer.append(_build_output_row(csv_row, r_aa, None))
                        with counters_lock:
                            counters["ok_assemblyai"] += 1
                        assemblyai_ok, assemblyai_error = True, None
                        assemblyai_summary = (r_aa.summary or "")[:180]
                    except Exception as e:
                        logger.exception("assemblyai failed for %s", uuid_)
                        assemblyai_writer.append(_build_output_row(csv_row, None, str(e)))
                        assemblyai_ok, assemblyai_error = False, str(e)[:200]
                        assemblyai_summary = ""

                with counters_lock:
                    counters["processed"] += 1
                    progress = f'{counters["processed"]}/{total}'

                _emit(
                    job, type="row_done",
                    index=i, total=total, call_uuid=uuid_,
                    progress=progress,
                    combined_ok=combined_ok, assemblyai_ok=assemblyai_ok,
                    combined_error=combined_error, assemblyai_error=assemblyai_error,
                    combined_summary=combined_summary, assemblyai_summary=assemblyai_summary,
                )
            finally:
                if audio_path and audio_path.exists():
                    try:
                        audio_path.unlink()
                    except OSError:
                        pass
                if job_tmp.exists():
                    shutil.rmtree(job_tmp, ignore_errors=True)

        max_workers = int(os.environ.get("MAX_WORKERS", "5"))
        logger.info("processing %d rows with max_workers=%d", total, max_workers)
        with ThreadPoolExecutor(max_workers=max_workers) as pool:
            futures = [
                pool.submit(_process_row, i, csv_row)
                for i, csv_row in enumerate(rows, start=1)
            ]
            for fut in as_completed(futures):
                try:
                    fut.result()
                except Exception:
                    logger.exception("row task crashed")

        _emit(
            job, type="done",
            total=total,
            ok_combined=counters["ok_combined"],
            ok_assemblyai=counters["ok_assemblyai"],
            skipped=counters["skipped"],
            modes=sorted(enabled),
            combined_csv="combined.csv" if combined_writer else None,
            assemblyai_csv="assemblyai.csv" if assemblyai_writer else None,
        )
    except Exception as e:
        logger.exception("job %s crashed", job.id)
        _emit(job, type="error", message=str(e))
    finally:
        if combined_writer:
            combined_writer.close()
        if assemblyai_writer:
            assemblyai_writer.close()
        job.done = True
        job.events.put(None)


def run_job(
    csv_path: str | Path,
    *,
    only_connected: bool = True,
    max_rows: Optional[int] = None,
) -> JobHandle:
    job = JobHandle(id=uuid.uuid4().hex[:12])
    with _JOBS_LOCK:
        _JOBS[job.id] = job
    t = threading.Thread(
        target=_worker,
        args=(job, Path(csv_path).expanduser(), only_connected, max_rows),
        daemon=True,
    )
    t.start()
    return job


def get_job(job_id: str) -> Optional[JobHandle]:
    with _JOBS_LOCK:
        return _JOBS.get(job_id)


def output_path(job_id: str, filename: str) -> Optional[Path]:
    """Return an on-disk path for a job output CSV, or None if invalid."""
    if filename not in ("combined.csv", "assemblyai.csv"):
        return None
    p = JOBS_DIR / job_id / filename
    return p if p.is_file() else None
