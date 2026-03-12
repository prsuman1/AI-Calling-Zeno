"""
Call Recording Watcher (Google Drive Edition)
==============================================
Polls a Google Drive folder for new audio recordings, automatically:
  1. Downloads the recording from Google Drive
  2. Transcribes via AssemblyAI (Hindi/multilingual support)
  3. Analyzes the transcript via Claude (Sonnet 4.6)
  4. Appends the analysis row to a Google Sheet
  5. Moves the processed file to a "Processed" folder in Drive

Google Drive structure:
  Call Recordings/          <- parent folder you create
    Inbound/                <- drop inbound recordings here
    Outbound/               <- drop outbound recordings here
    Processed/              <- auto-created by watcher
      Inbound/
      Outbound/

Usage:
  python watcher.py                  # watch mode (runs forever)
  python watcher.py --once           # process once and exit
  python watcher.py --interval 30    # check every 30 seconds (default: 30)
"""

import os
import sys
import json
import time
import logging
import argparse
import tempfile
from pathlib import Path
from datetime import datetime

import assemblyai as aai
import anthropic
from google.oauth2.service_account import Credentials
from googleapiclient.discovery import build
from googleapiclient.http import MediaIoBaseDownload
import io

# ─── Logging ──────────────────────────────────────────────────

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)-7s  %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger("watcher")


# ─── Configuration ────────────────────────────────────────────

SCRIPT_DIR = Path(__file__).parent
CONFIG_PATH = SCRIPT_DIR / "config.json"

AUDIO_MIME_TYPES = [
    "audio/mpeg", "audio/mp3", "audio/wav", "audio/x-wav", "audio/ogg",
    "audio/flac", "audio/aac", "audio/x-m4a", "audio/mp4", "audio/amr",
    "audio/webm", "audio/x-ms-wma", "video/mp4",
]

AUDIO_EXTENSIONS = {".mp3", ".wav", ".m4a", ".ogg", ".flac", ".aac", ".wma", ".webm", ".mp4", ".amr"}


def load_config():
    """Load configuration from config.json (local) or environment variables (Render)."""
    if CONFIG_PATH.exists():
        with open(CONFIG_PATH, "r") as f:
            config = json.load(f)
    else:
        config = {
            "assemblyai_api_key": os.environ.get("ASSEMBLYAI_API_KEY", ""),
            "anthropic_api_key": os.environ.get("ANTHROPIC_API_KEY", ""),
            "google_sheet_id": os.environ.get("GOOGLE_SHEET_ID", ""),
            "google_service_account_json": os.environ.get("GOOGLE_SERVICE_ACCOUNT_JSON", ""),
            "drive_inbound_folder_id": os.environ.get("DRIVE_INBOUND_FOLDER_ID", ""),
            "drive_outbound_folder_id": os.environ.get("DRIVE_OUTBOUND_FOLDER_ID", ""),
            "drive_processed_inbound_folder_id": os.environ.get("DRIVE_PROCESSED_INBOUND_FOLDER_ID", ""),
            "drive_processed_outbound_folder_id": os.environ.get("DRIVE_PROCESSED_OUTBOUND_FOLDER_ID", ""),
            "claude_model": os.environ.get("CLAUDE_MODEL", "claude-sonnet-4-6"),
        }

    required = ["assemblyai_api_key", "anthropic_api_key", "google_sheet_id"]
    missing = [k for k in required if not config.get(k)]
    if missing:
        logger.error(f"Missing config: {', '.join(missing)}")
        sys.exit(1)

    if not config.get("google_service_account_path") and not config.get("google_service_account_json"):
        logger.error("Need either 'google_service_account_path' or 'google_service_account_json'")
        sys.exit(1)

    if not config.get("drive_inbound_folder_id") or not config.get("drive_outbound_folder_id"):
        logger.error("Missing 'drive_inbound_folder_id' and/or 'drive_outbound_folder_id'")
        sys.exit(1)

    return config


# ─── Attribute Definitions ────────────────────────────────────

INBOUND_ATTRS = [
    "wait_hold_time_instances", "repeat_call_flag", "primary_intent", "multi_intent_flag",
    "call_preventable", "secondary_hidden_intent", "intent_recognized_correctly", "complaint_type",
    "complaint_severity", "fcr", "resolution_promised", "unresolved_intent_at_end",
    "overall_sentiment", "sentiment_arc", "emotional_peak_moment", "specific_emotions_detected",
    "emotional_intensity_score", "closing_sentiment_delta", "expressed_satisfaction",
    "agent_mentioned_generic", "customer_reaction_generic", "reason_resistance_generic",
    "generic_switch_completed", "upsell_crosssell_opportunity", "upsell_crosssell_attempt",
    "greeting_quality", "active_listening_signals", "empathy_markers", "closing_quality",
    "dead_air_filler_words", "agent_handled_objection", "negative_agent_behavior_flags",
    "agent_speech_rate", "background_noise_agent",
]

OUTBOUND_ATTRS = [
    "primary_call_objective", "call_objective_achieved", "reason_for_non_achievement",
    "customer_action_committed", "follow_up_required", "follow_up_to_inbound_complaint",
    "customer_receptivity_at_opening", "opt_out_expressed", "dissatisfaction_with_contact",
    "overall_sentiment", "sentiment_arc", "emotional_peak_moment", "specific_emotions_detected",
    "emotional_intensity_score", "closing_sentiment_delta", "expressed_satisfaction",
    "agent_mentioned_generic", "substitution_pitch_quality", "customer_reaction_generic",
    "reason_resistance_generic", "generic_switch_completed", "upsell_crosssell_opportunity",
    "upsell_crosssell_attempt", "customer_referenced_digital", "competitor_mentioned",
    "greeting_quality", "active_listening_signals", "empathy_markers", "closing_quality",
    "dead_air_filler_words", "agent_handled_objection", "negative_agent_behavior_flags",
    "agent_speech_rate",
]

META_COLS = [
    "filename", "call_type", "date", "time", "duration_seconds",
    "duration_formatted", "word_count", "audio_format", "file_size_mb",
    "summary", "transcript",
]


def get_attrs_for_type(call_type):
    return OUTBOUND_ATTRS if call_type == "outbound" else INBOUND_ATTRS


# ─── Analysis Prompts ─────────────────────────────────────────

INBOUND_PROMPT = """ROLE
You are an enterprise-grade AI analyst for inbound CRM calls at a healthcare/pharmacy company.
You will receive a pre-generated transcript (produced by an external speech-to-text engine). Your sole task is to analyze it and return structured JSON.

INPUT
- A text transcript of one inbound CRM call (order, query, or complaint).
- Speaker labels (e.g. "Speaker A", "Speaker B") are assigned by the transcription engine. Infer who is the Agent and who is the Customer from conversational context (greeting style, asking for order details, providing help = Agent; calling in, stating problems, asking questions = Customer).
- The transcript may contain Hindi, Hinglish (Hindi-English mix), or regional language fragments. Analyze meaning in the original language — do not skip non-English content.
- Transcription artifacts (repeated words, filler sounds, incomplete sentences) are normal. Do not treat them as meaningful signal unless they indicate hesitation or emotional state.

EVIDENCE STANDARD
- Every analytical value must be directly supported by explicit evidence in the transcript text.
- If evidence is insufficient, ambiguous, or absent, return "Unknown" for that field.
- Never infer, interpolate, speculate, or guess.
- Prefer "Unknown" over incorrect certainty.

OUTPUT FORMAT
Return ONLY a valid JSON object (no markdown fences, no commentary) with exactly two keys:
1. "summary": A 2-3 sentence factual overview of the call.
2. "attributes": An object with EXACTLY these 34 keys in this order:

wait_hold_time_instances, repeat_call_flag, primary_intent, multi_intent_flag, call_preventable, secondary_hidden_intent, intent_recognized_correctly, complaint_type, complaint_severity, fcr, resolution_promised, unresolved_intent_at_end, overall_sentiment, sentiment_arc, emotional_peak_moment, specific_emotions_detected, emotional_intensity_score, closing_sentiment_delta, expressed_satisfaction, agent_mentioned_generic, customer_reaction_generic, reason_resistance_generic, generic_switch_completed, upsell_crosssell_opportunity, upsell_crosssell_attempt, greeting_quality, active_listening_signals, empathy_markers, closing_quality, dead_air_filler_words, agent_handled_objection, negative_agent_behavior_flags, agent_speech_rate, background_noise_agent

STRICT RULES
- Output ONLY the JSON object. No text before or after.
- All values must be flat strings or integers.
- For numeric fields, return integers only.
- Do not add keys beyond the 34 listed above.
- When uncertain, use "Unknown"."""


OUTBOUND_PROMPT = """ROLE
You are an enterprise-grade AI analyst for outbound CRM calls at a healthcare/pharmacy company.
You will receive a pre-generated transcript (produced by an external speech-to-text engine). Your sole task is to analyze it and return structured JSON.

INPUT
- A text transcript of one outbound CRM call (follow-up, feedback collection, order confirmation, generic substitution pitch, or proactive outreach).
- Speaker labels (e.g. "Speaker A", "Speaker B") are assigned by the transcription engine. Infer who is the Agent and who is the Customer from conversational context (initiating the call, introducing themselves as company rep = Agent; receiving the call, confirming identity = Customer).
- The transcript may contain Hindi, Hinglish (Hindi-English mix), or regional language fragments. Analyze meaning in the original language — do not skip non-English content.
- Transcription artifacts (repeated words, filler sounds, incomplete sentences) are normal. Do not treat them as meaningful signal unless they indicate hesitation or emotional state.

EVIDENCE STANDARD
- Every analytical value must be directly supported by explicit evidence in the transcript text.
- If evidence is insufficient, ambiguous, or absent, return "Unknown" for that field.
- Never infer, interpolate, speculate, or guess.
- Prefer "Unknown" over incorrect certainty.

OUTPUT FORMAT
Return ONLY a valid JSON object (no markdown fences, no commentary) with exactly two keys:
1. "summary": A 2-3 sentence factual overview of the call.
2. "attributes": An object with EXACTLY these 33 keys in this order:

primary_call_objective, call_objective_achieved, reason_for_non_achievement, customer_action_committed, follow_up_required, follow_up_to_inbound_complaint, customer_receptivity_at_opening, opt_out_expressed, dissatisfaction_with_contact, overall_sentiment, sentiment_arc, emotional_peak_moment, specific_emotions_detected, emotional_intensity_score, closing_sentiment_delta, expressed_satisfaction, agent_mentioned_generic, substitution_pitch_quality, customer_reaction_generic, reason_resistance_generic, generic_switch_completed, upsell_crosssell_opportunity, upsell_crosssell_attempt, customer_referenced_digital, competitor_mentioned, greeting_quality, active_listening_signals, empathy_markers, closing_quality, dead_air_filler_words, agent_handled_objection, negative_agent_behavior_flags, agent_speech_rate

STRICT RULES
- Output ONLY the JSON object. No text before or after.
- All values must be flat strings or integers.
- For numeric fields, return integers only.
- Do not add keys beyond the 33 listed above.
- When uncertain, use "Unknown"."""


def get_prompt_for_type(call_type):
    return OUTBOUND_PROMPT if call_type == "outbound" else INBOUND_PROMPT


# ─── Google Services ──────────────────────────────────────────

def get_google_credentials(config):
    """Build Google credentials from service account file or JSON string."""
    scopes = [
        "https://www.googleapis.com/auth/spreadsheets",
        "https://www.googleapis.com/auth/drive",
    ]

    if config.get("google_service_account_path"):
        sa_path = config["google_service_account_path"]
        if not Path(sa_path).is_absolute():
            sa_path = SCRIPT_DIR / sa_path
        if not Path(sa_path).exists():
            logger.error(f"Service account key not found: {sa_path}")
            return None
        return Credentials.from_service_account_file(str(sa_path), scopes=scopes)

    elif config.get("google_service_account_json"):
        creds_data = json.loads(config["google_service_account_json"])
        return Credentials.from_service_account_info(creds_data, scopes=scopes)

    return None


def get_services(config):
    """Create Google Sheets + Drive API services."""
    creds = get_google_credentials(config)
    if not creds:
        return None, None

    try:
        sheets = build("sheets", "v4", credentials=creds, cache_discovery=False)
        drive = build("drive", "v3", credentials=creds, cache_discovery=False)
        return sheets, drive
    except Exception as e:
        logger.error(f"Failed to init Google services: {e}")
        return None, None


# ─── Google Drive Operations ──────────────────────────────────

def list_audio_files(drive_service, folder_id):
    """List audio files in a Google Drive folder."""
    try:
        query = f"'{folder_id}' in parents and trashed = false"
        results = drive_service.files().list(
            q=query,
            fields="files(id, name, mimeType, size, createdTime)",
            orderBy="createdTime",
            pageSize=50,
        ).execute()

        files = results.get("files", [])
        audio_files = []
        for f in files:
            name = f.get("name", "")
            mime = f.get("mimeType", "")
            ext = Path(name).suffix.lower()
            if ext in AUDIO_EXTENSIONS or mime in AUDIO_MIME_TYPES:
                audio_files.append(f)

        return audio_files

    except Exception as e:
        logger.error(f"Error listing Drive folder {folder_id}: {e}")
        return []


def download_file(drive_service, file_id, filename):
    """Download a file from Google Drive to a temp location."""
    try:
        request = drive_service.files().get_media(fileId=file_id)
        tmp_dir = Path(tempfile.gettempdir()) / "call-analyzer"
        tmp_dir.mkdir(parents=True, exist_ok=True)
        filepath = tmp_dir / filename

        with open(filepath, "wb") as f:
            downloader = MediaIoBaseDownload(f, request)
            done = False
            while not done:
                status, done = downloader.next_chunk()

        return filepath

    except Exception as e:
        logger.error(f"Error downloading {filename}: {e}")
        return None


def move_file_to_folder(drive_service, file_id, dest_folder_id):
    """Move a file to another Google Drive folder."""
    try:
        file = drive_service.files().get(fileId=file_id, fields="parents").execute()
        current_parents = ",".join(file.get("parents", []))

        drive_service.files().update(
            fileId=file_id,
            addParents=dest_folder_id,
            removeParents=current_parents,
            fields="id, parents",
        ).execute()
        return True

    except Exception as e:
        logger.error(f"Error moving file {file_id}: {e}")
        return False


def find_or_create_folder(drive_service, name, parent_id):
    """Find a folder by name inside a parent, or create it."""
    try:
        query = (
            f"'{parent_id}' in parents and name = '{name}' "
            f"and mimeType = 'application/vnd.google-apps.folder' and trashed = false"
        )
        results = drive_service.files().list(q=query, fields="files(id)").execute()
        files = results.get("files", [])

        if files:
            return files[0]["id"]

        metadata = {
            "name": name,
            "mimeType": "application/vnd.google-apps.folder",
            "parents": [parent_id],
        }
        folder = drive_service.files().create(body=metadata, fields="id").execute()
        logger.info(f"Created Drive folder: {name}")
        return folder["id"]

    except Exception as e:
        logger.error(f"Error finding/creating folder '{name}': {e}")
        return None


def ensure_processed_folders(drive_service, config):
    """Create Processed/Inbound and Processed/Outbound folders if needed."""
    if config.get("drive_processed_inbound_folder_id") and config.get("drive_processed_outbound_folder_id"):
        return

    try:
        inbound_file = drive_service.files().get(
            fileId=config["drive_inbound_folder_id"], fields="parents"
        ).execute()
        parent_id = inbound_file.get("parents", [None])[0]
    except Exception:
        logger.warning("Could not find parent folder. Set processed folder IDs manually.")
        return

    if not parent_id:
        return

    processed_id = find_or_create_folder(drive_service, "Processed", parent_id)
    if not processed_id:
        return

    proc_inbound = find_or_create_folder(drive_service, "Inbound", processed_id)
    proc_outbound = find_or_create_folder(drive_service, "Outbound", processed_id)

    config["drive_processed_inbound_folder_id"] = proc_inbound
    config["drive_processed_outbound_folder_id"] = proc_outbound
    logger.info(f"Processed folders ready")


# ─── Google Sheets ────────────────────────────────────────────

def ensure_sheet_tab(sheets_service, spreadsheet_id, call_type):
    """Create 'Inbound' or 'Outbound' tab with headers if needed."""
    sheet_name = "Inbound" if call_type == "inbound" else "Outbound"
    attrs = get_attrs_for_type(call_type)
    headers = META_COLS + attrs

    try:
        spreadsheet = sheets_service.spreadsheets().get(spreadsheetId=spreadsheet_id).execute()
        existing = [s["properties"]["title"] for s in spreadsheet.get("sheets", [])]

        if sheet_name not in existing:
            sheets_service.spreadsheets().batchUpdate(
                spreadsheetId=spreadsheet_id,
                body={"requests": [{"addSheet": {"properties": {"title": sheet_name}}}]},
            ).execute()

            sheets_service.spreadsheets().values().update(
                spreadsheetId=spreadsheet_id,
                range=f"'{sheet_name}'!A1",
                valueInputOption="RAW",
                body={"values": [headers]},
            ).execute()
            logger.info(f"Created sheet tab '{sheet_name}' with {len(headers)} headers")

        return sheet_name
    except Exception as e:
        logger.error(f"Error setting up sheet tab: {e}")
        return sheet_name


def append_row(sheets_service, spreadsheet_id, call_type, metadata, attributes):
    """Append one analysis row to Google Sheets."""
    sheet_name = ensure_sheet_tab(sheets_service, spreadsheet_id, call_type)
    attrs = get_attrs_for_type(call_type)

    row = []
    for col in META_COLS:
        row.append(str(metadata.get(col, "")))
    for col in attrs:
        row.append(str(attributes.get(col, "Unknown")))

    sheets_service.spreadsheets().values().append(
        spreadsheetId=spreadsheet_id,
        range=f"'{sheet_name}'!A1",
        valueInputOption="RAW",
        insertDataOption="INSERT_ROWS",
        body={"values": [row]},
    ).execute()
    logger.info(f"Row appended to '{sheet_name}'")


# ─── Transcription & Analysis ────────────────────────────────

def transcribe_audio(filepath, config):
    """Transcribe audio file using AssemblyAI."""
    aai.settings.api_key = config["assemblyai_api_key"]

    aai_config = aai.TranscriptionConfig(
        speech_models=["universal-2"],
        speaker_labels=True,
        auto_highlights=True,
    )
    transcriber = aai.Transcriber()
    transcript = transcriber.transcribe(str(filepath), config=aai_config)

    if transcript.status == aai.TranscriptStatus.error:
        raise RuntimeError(f"Transcription failed: {transcript.error}")

    return {
        "text": transcript.text or "",
        "duration_seconds": transcript.audio_duration or 0,
    }


def analyze_transcript(transcript_text, call_type, config):
    """Analyze transcript using Claude."""
    client = anthropic.Anthropic(api_key=config["anthropic_api_key"])
    model = config.get("claude_model", "claude-sonnet-4-6")
    prompt = get_prompt_for_type(call_type)

    system_prompt = """You are an expert audio transcript analyst.
You will be given a transcript and an analysis prompt.
Respond with a JSON object containing two keys:
1. "summary": A free-text analysis based on the prompt.
2. "attributes": An object with key-value pairs of extracted attributes.
Respond ONLY with valid JSON, no markdown fences."""

    user_message = f"""## Transcript
{transcript_text}

## Analysis Instructions
{prompt}

Respond with JSON containing "summary" and "attributes" keys."""

    message = client.messages.create(
        model=model,
        max_tokens=4096,
        system=system_prompt,
        messages=[{"role": "user", "content": user_message}],
    )

    response_text = message.content[0].text.strip()

    if response_text.startswith("```"):
        response_text = response_text.split("\n", 1)[1]
        response_text = response_text.rsplit("```", 1)[0]

    result = json.loads(response_text)
    return result.get("summary", ""), result.get("attributes", {})


# ─── Pipeline ─────────────────────────────────────────────────

def format_duration(seconds):
    if not seconds or seconds <= 0:
        return "0s"
    m = int(seconds) // 60
    s = int(seconds) % 60
    return f"{m}m {s}s" if m > 0 else f"{s}s"


def process_file(drive_file, call_type, config, sheets_service, drive_service):
    """Full pipeline for one audio file from Google Drive."""
    file_id = drive_file["id"]
    filename = drive_file["name"]
    file_size_bytes = int(drive_file.get("size", 0))
    file_size_mb = round(file_size_bytes / (1024 * 1024), 2)
    audio_format = Path(filename).suffix.lstrip(".").lower()

    logger.info(f"Processing: {filename} ({call_type}, {file_size_mb}MB)")

    # Step 1: Download from Drive
    logger.info(f"  Downloading from Google Drive...")
    filepath = download_file(drive_service, file_id, filename)
    if not filepath:
        return False

    try:
        # Step 2: Transcribe
        logger.info(f"  Transcribing ({audio_format})...")
        t_result = transcribe_audio(filepath, config)
        full_text = t_result["text"]
        duration = t_result["duration_seconds"]
        word_count = len(full_text.split())

        if not full_text.strip():
            logger.warning(f"  Empty transcript — skipping {filename}")
            return False

        logger.info(f"  Transcribed: {word_count} words, {format_duration(duration)}")

        # Step 3: Analyze with Claude
        logger.info(f"  Analyzing with Claude...")
        summary, attributes = analyze_transcript(full_text, call_type, config)
        logger.info(f"  Analysis complete: {len(attributes)} attributes")

        # Step 4: Write to Google Sheets
        logger.info(f"  Writing to Google Sheet...")
        now = datetime.now()
        metadata = {
            "filename": filename,
            "call_type": call_type,
            "date": now.strftime("%Y-%m-%d"),
            "time": now.strftime("%H:%M:%S"),
            "duration_seconds": round(duration),
            "duration_formatted": format_duration(duration),
            "word_count": word_count,
            "audio_format": audio_format,
            "file_size_mb": file_size_mb,
            "summary": summary,
            "transcript": full_text,
        }
        append_row(sheets_service, config["google_sheet_id"], call_type, metadata, attributes)

        # Step 5: Move to Processed folder in Drive
        proc_folder_key = f"drive_processed_{call_type}_folder_id"
        proc_folder_id = config.get(proc_folder_key)
        if proc_folder_id:
            logger.info(f"  Moving to Processed/{call_type.title()}/...")
            move_file_to_folder(drive_service, file_id, proc_folder_id)
        else:
            logger.warning(f"  No processed folder — file stays in inbox")

        logger.info(f"  DONE: {filename}")
        return True

    finally:
        if filepath and filepath.exists():
            filepath.unlink()


# ─── Main Watch Loop ──────────────────────────────────────────

def scan_and_process(config, sheets_service, drive_service):
    """Scan Drive inbox folders and process new files."""
    processed_count = 0

    for call_type in ["inbound", "outbound"]:
        folder_id = config.get(f"drive_{call_type}_folder_id")
        if not folder_id:
            continue

        audio_files = list_audio_files(drive_service, folder_id)
        if audio_files:
            logger.info(f"Found {len(audio_files)} new {call_type} file(s)")

        for drive_file in audio_files:
            try:
                success = process_file(drive_file, call_type, config, sheets_service, drive_service)
                if success:
                    processed_count += 1
            except Exception as e:
                logger.error(f"  ERROR processing {drive_file['name']}: {e}")

    return processed_count


def watch(config, interval=30):
    """Main watch loop — runs forever."""
    logger.info("=" * 60)
    logger.info("  Call Recording Watcher (Google Drive)")
    logger.info(f"  Polling every {interval} seconds")
    logger.info(f"  Sheet: https://docs.google.com/spreadsheets/d/{config['google_sheet_id']}")
    logger.info(f"  Model: {config.get('claude_model', 'claude-sonnet-4-6')}")
    logger.info("=" * 60)
    logger.info("Drop audio files into your Drive Inbound/Outbound folders.")
    logger.info("Press Ctrl+C to stop.\n")

    sheets_service, drive_service = get_services(config)
    if not sheets_service or not drive_service:
        logger.error("Cannot connect to Google services. Check credentials.")
        sys.exit(1)

    ensure_processed_folders(drive_service, config)

    while True:
        try:
            count = scan_and_process(config, sheets_service, drive_service)
            if count > 0:
                logger.info(f"Batch complete: {count} file(s) processed\n")
        except KeyboardInterrupt:
            logger.info("\nStopping watcher.")
            break
        except Exception as e:
            logger.error(f"Scan error: {e}")

        try:
            time.sleep(interval)
        except KeyboardInterrupt:
            logger.info("\nStopping watcher.")
            break


def main():
    parser = argparse.ArgumentParser(description="Watch Google Drive for call recordings.")
    parser.add_argument("--once", action="store_true", help="Process once and exit")
    parser.add_argument("--interval", type=int, default=30, help="Seconds between checks (default: 30)")
    args = parser.parse_args()

    config = load_config()

    if args.once:
        sheets_service, drive_service = get_services(config)
        if not sheets_service or not drive_service:
            logger.error("Cannot connect to Google services.")
            sys.exit(1)
        ensure_processed_folders(drive_service, config)
        count = scan_and_process(config, sheets_service, drive_service)
        logger.info(f"Done. Processed {count} file(s).")
    else:
        watch(config, interval=args.interval)


if __name__ == "__main__":
    main()
