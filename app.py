"""Flask UI + SSE progress stream.

Upload a CSV (Onextel CDR export). For each row, the app runs BOTH analysis
pipelines — Gemini combined-mode and AssemblyAI+Sonnet — and produces two
downloadable CSVs for comparison. No Redshift.
"""
from __future__ import annotations

import json
import logging
import os
import signal
import sys
import tempfile
from pathlib import Path

from dotenv import load_dotenv
from flask import Flask, Response, jsonify, render_template, request, send_from_directory

# Load env BEFORE importing modules that read os.environ at call time.
load_dotenv(Path(__file__).parent / ".env")

from csv_ingest import preview_csv  # noqa: E402
from pipeline import JOBS_DIR, get_job, output_path, run_job  # noqa: E402

logging.basicConfig(
    level=os.environ.get("LOG_LEVEL", "INFO"),
    format="%(asctime)s  %(levelname)-7s  %(name)s  %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger("app")

app = Flask(__name__)
app.secret_key = os.environ.get("FLASK_SECRET_KEY", "dev-secret")
app.config["MAX_CONTENT_LENGTH"] = int(os.environ.get("MAX_CSV_UPLOAD_MB", "50")) * 1024 * 1024

UPLOAD_DIR = Path(tempfile.gettempdir()) / "call-analyzer-uploads"
UPLOAD_DIR.mkdir(parents=True, exist_ok=True)


# ─── Routes ─────────────────────────────────────────────────────

@app.route("/")
def index():
    return render_template(
        "index.html",
        audio_model=os.environ.get("OPENROUTER_MODEL", "google/gemini-2.5-flash"),
        analysis_model=os.environ.get("OPENROUTER_ANALYSIS_MODEL", "anthropic/claude-sonnet-4.5"),
    )


def _save_upload(fs_file) -> Path:
    if not fs_file or not fs_file.filename:
        raise ValueError("no file uploaded")
    if not fs_file.filename.lower().endswith((".csv", ".tsv")):
        raise ValueError("file must be .csv or .tsv")
    import uuid as _uuid
    dest = UPLOAD_DIR / f"{_uuid.uuid4().hex[:12]}__{Path(fs_file.filename).name}"
    fs_file.save(dest)
    return dest


@app.route("/preview", methods=["POST"])
def preview():
    try:
        csv_path = _save_upload(request.files.get("file"))
    except Exception as e:
        return jsonify(error=str(e)), 400
    try:
        min_secs = int(os.environ.get("MIN_CONVERSATION_SECONDS", "30"))
        info = preview_csv(csv_path, limit=5, min_seconds=min_secs)
        info["upload_id"] = csv_path.name
        return jsonify(info)
    except Exception as e:
        return jsonify(error=str(e)), 400


@app.route("/process", methods=["POST"])
def process():
    data = request.form if request.form else (request.get_json(silent=True) or {})
    upload_id = (data.get("upload_id") or "").strip()
    audio_model = (data.get("audio_model") or "").strip()
    analysis_model = (data.get("analysis_model") or "").strip()
    only_connected = str(data.get("only_connected", "true")).lower() not in ("false", "0", "no", "off")
    max_rows = data.get("max_rows")

    if audio_model:
        os.environ["OPENROUTER_MODEL"] = audio_model
    if analysis_model:
        os.environ["OPENROUTER_ANALYSIS_MODEL"] = analysis_model

    # Keys
    gemini_key = os.environ.get("OPENROUTER_API_KEY_GEMINI") or os.environ.get("OPENROUTER_API_KEY")
    sonnet_key = os.environ.get("OPENROUTER_API_KEY_SONNET") or os.environ.get("OPENROUTER_API_KEY")
    if not gemini_key:
        return jsonify(error="OPENROUTER_API_KEY_GEMINI (or OPENROUTER_API_KEY) is not set"), 400
    if not sonnet_key:
        return jsonify(error="OPENROUTER_API_KEY_SONNET (or OPENROUTER_API_KEY) is not set"), 400
    if not os.environ.get("ASSEMBLYAI_API_KEY"):
        return jsonify(error="ASSEMBLYAI_API_KEY is not set"), 400

    if upload_id:
        candidate = UPLOAD_DIR / upload_id
        if not candidate.is_file():
            return jsonify(error=f"unknown upload_id: {upload_id}"), 400
        csv_path = candidate
    else:
        try:
            csv_path = _save_upload(request.files.get("file"))
        except Exception as e:
            return jsonify(error=str(e)), 400

    try:
        max_rows_int = int(max_rows) if max_rows else None
    except ValueError:
        max_rows_int = None

    job = run_job(csv_path, only_connected=only_connected, max_rows=max_rows_int)
    return jsonify(job_id=job.id)


@app.route("/events/<job_id>")
def events(job_id: str):
    job = get_job(job_id)
    if not job:
        return jsonify(error="unknown job"), 404

    def stream():
        while True:
            evt = job.events.get()
            if evt is None:
                yield "event: end\ndata: {}\n\n"
                return
            yield f"data: {json.dumps(evt, ensure_ascii=False)}\n\n"

    return Response(stream(), mimetype="text/event-stream")


@app.route("/download/<job_id>/<filename>")
def download(job_id: str, filename: str):
    path = output_path(job_id, filename)
    if not path:
        return jsonify(error="unknown file"), 404
    # Friendly download filename incorporates the job id for traceability.
    nice = f"{Path(filename).stem}-{job_id}.csv"
    return send_from_directory(
        path.parent, path.name,
        as_attachment=True, download_name=nice, mimetype="text/csv",
    )


@app.route("/health")
def health():
    return jsonify(
        gemini_key=bool(os.environ.get("OPENROUTER_API_KEY_GEMINI")),
        sonnet_key=bool(os.environ.get("OPENROUTER_API_KEY_SONNET")),
        fallback_key=bool(os.environ.get("OPENROUTER_API_KEY")),
        assemblyai_key=bool(os.environ.get("ASSEMBLYAI_API_KEY")),
        audio_model=os.environ.get("OPENROUTER_MODEL", "google/gemini-2.5-flash"),
        analysis_model=os.environ.get("OPENROUTER_ANALYSIS_MODEL", "anthropic/claude-sonnet-4.5"),
        max_workers=int(os.environ.get("MAX_WORKERS", "3")),
    )


# ─── Graceful shutdown ──────────────────────────────────────────

def _shutdown(signum, _frame):
    logger.info("signal %s received — shutting down", signum)
    sys.exit(0)


signal.signal(signal.SIGINT, _shutdown)
signal.signal(signal.SIGTERM, _shutdown)


if __name__ == "__main__":
    host = os.environ.get("FLASK_HOST", "127.0.0.1")
    port = int(os.environ.get("FLASK_PORT", "5000"))
    logger.info("Starting Call Analyzer on http://%s:%s", host, port)
    app.run(host=host, port=port, debug=False, threaded=True)
