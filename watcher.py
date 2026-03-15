"""
Call Recording Watcher (Google Drive → AssemblyAI → Claude → Google Sheets)
===========================================================================
Polls Google Drive folders for new audio recordings, automatically:
  1. Downloads the recording from Google Drive
  2. Transcribes via AssemblyAI (Hindi/multilingual via universal-2)
  3. Analyzes the transcript via Claude (Sonnet 4.6)
  4. Appends the analysis row to a Google Sheet
  5. Moves the processed file to a "Processed" folder in Drive

Designed to run as a GitHub Action (every 5 min) or locally.

Usage:
  python watcher.py --once           # process once and exit (GitHub Actions)
  python watcher.py                  # watch mode (local, runs forever)
  python watcher.py --interval 30    # custom interval in seconds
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

# ─── Logging ──────────────────────────────────────────────────

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)-7s  %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger("watcher")

SCRIPT_DIR = Path(__file__).parent
CONFIG_PATH = SCRIPT_DIR / "config.json"

AUDIO_EXTENSIONS = {".mp3", ".wav", ".m4a", ".ogg", ".flac", ".aac", ".wma", ".webm", ".mp4", ".amr"}
AUDIO_MIME_TYPES = [
    "audio/mpeg", "audio/mp3", "audio/wav", "audio/x-wav", "audio/ogg",
    "audio/flac", "audio/aac", "audio/x-m4a", "audio/mp4", "audio/amr",
    "audio/webm", "audio/x-ms-wma", "video/mp4",
]


# ─── Configuration ────────────────────────────────────────────

def load_config():
    """Load from config.json (local) or environment variables (GitHub Actions)."""
    if CONFIG_PATH.exists():
        with open(CONFIG_PATH, "r") as f:
            return json.load(f)

    return {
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


# ─── Attribute Definitions ────────────────────────────────────

INBOUND_ATTRS = [
    "repeat_call_flag", "primary_intent",
    "call_preventable", "secondary_hidden_intent", "intent_recognized_correctly", "complaint_type",
    "complaint_severity", "fcr", "resolution_promised", "unresolved_intent_at_end",
    "overall_sentiment", "sentiment_arc", "emotional_peak_moment", "specific_emotions_detected",
    "emotional_intensity_score", "expressed_satisfaction",
    "agent_mentioned_generic", "customer_reaction_generic", "reason_resistance_generic",
    "generic_switch_completed", "upsell_crosssell_opportunity", "upsell_crosssell_attempt",
    "greeting_quality", "active_listening_signals", "empathy_markers", "closing_quality",
    "agent_handled_objection", "negative_agent_behavior_flags",
]

OUTBOUND_ATTRS = [
    "primary_call_objective", "call_objective_achieved", "reason_for_non_achievement",
    "customer_action_committed", "follow_up_required", "follow_up_to_inbound_complaint",
    "customer_receptivity_at_opening", "opt_out_expressed", "dissatisfaction_with_contact",
    "overall_sentiment", "sentiment_arc", "emotional_peak_moment", "specific_emotions_detected",
    "emotional_intensity_score", "expressed_satisfaction",
    "agent_mentioned_generic", "substitution_pitch_quality", "customer_reaction_generic",
    "reason_resistance_generic", "generic_switch_completed", "upsell_crosssell_opportunity",
    "upsell_crosssell_attempt", "customer_referenced_digital", "competitor_mentioned",
    "greeting_quality", "active_listening_signals", "empathy_markers", "closing_quality",
    "agent_handled_objection", "negative_agent_behavior_flags",
]

META_COLS = [
    "filename", "call_type", "date", "time", "duration_seconds",
    "duration_formatted", "word_count", "audio_format", "file_size_mb",
    "summary", "transcript",
]


def get_attrs_for_type(t):
    return OUTBOUND_ATTRS if t == "outbound" else INBOUND_ATTRS


# ─── Analysis Prompts ─────────────────────────────────────────

INBOUND_PROMPT = """ROLE
You are an enterprise-grade AI analyst for inbound CRM calls at a healthcare/pharmacy company.
You will receive a pre-generated transcript (produced by an external speech-to-text engine). Your sole task is to analyze it and return structured JSON.

INPUT
- A text transcript of one inbound CRM call (order, query, or complaint).
- Speaker labels (e.g. "Speaker A", "Speaker B") are assigned by the transcription engine. Infer who is the Agent and who is the Customer from conversational context.
- The transcript may contain Hindi, Hinglish (Hindi-English mix), or regional language fragments. Analyze meaning in the original language.
- Transcription artifacts (repeated words, filler sounds) are normal.

EVIDENCE STANDARD
- Every value must be directly supported by explicit evidence in the transcript.
- If evidence is insufficient, return "Unknown".
- Never infer, interpolate, or guess. Prefer "Unknown" over incorrect certainty.

OUTPUT FORMAT
Return ONLY a valid JSON object (no markdown fences, no commentary) with exactly two keys:
1. "summary": A 2-3 sentence factual overview.
2. "attributes": An object with EXACTLY these 28 keys in order:

repeat_call_flag, primary_intent, call_preventable, secondary_hidden_intent, intent_recognized_correctly, complaint_type, complaint_severity, fcr, resolution_promised, unresolved_intent_at_end, overall_sentiment, sentiment_arc, emotional_peak_moment, specific_emotions_detected, emotional_intensity_score, expressed_satisfaction, agent_mentioned_generic, customer_reaction_generic, reason_resistance_generic, generic_switch_completed, upsell_crosssell_opportunity, upsell_crosssell_attempt, greeting_quality, active_listening_signals, empathy_markers, closing_quality, agent_handled_objection, negative_agent_behavior_flags

ATTRIBUTE DEFINITIONS (use these decision boundaries):
- complaint_severity: mild = customer mentions issue calmly, no health/safety/financial impact; serious = customer is upset, involves wrong medication, significant financial loss, or repeated failures; urgent = customer health at risk, critical medication missing, or customer threatens legal/regulatory action. (mild/serious/urgent/None)
- fcr: fully = issue completely resolved and customer confirms or accepts; partially = some progress but customer still needs callback or wait; not resolved = no resolution provided. (fully/partially/not resolved)
- emotional_intensity_score: low = calm and matter-of-fact; moderate = noticeable emotion but controlled; high = strong language, shouting indicators, crying, extreme distress or gratitude. (low/moderate/high)
- active_listening_signals: present = agent paraphrases customer's issue or confirms specific details; weak = only generic acknowledgments like "okay", "hmm"; absent = agent talks over customer or ignores what they said. (present/weak/absent)
- empathy_markers: yes = agent explicitly acknowledges customer's emotion or situation (e.g. "I understand how frustrating that must be"). Being polite ("sure", "no problem") does NOT count. If yes, quote the phrase. (yes/no)

RULES: Output ONLY JSON. All values flat strings. No extra keys. When uncertain use "Unknown"."""


OUTBOUND_PROMPT = """ROLE
You are an enterprise-grade AI analyst for outbound CRM calls at a healthcare/pharmacy company.
You will receive a pre-generated transcript (produced by an external speech-to-text engine). Your sole task is to analyze it and return structured JSON.

INPUT
- A text transcript of one outbound CRM call (follow-up, feedback, order confirmation, generic pitch, or outreach).
- Speaker labels are assigned by the transcription engine. Infer Agent vs Customer from context.
- May contain Hindi, Hinglish, or regional languages. Analyze in original language.
- Transcription artifacts are normal.

EVIDENCE STANDARD
- Every value must be directly supported by explicit evidence in the transcript.
- If evidence is insufficient, return "Unknown".
- Never infer, interpolate, or guess. Prefer "Unknown" over incorrect certainty.

OUTPUT FORMAT
Return ONLY a valid JSON object (no markdown fences, no commentary) with exactly two keys:
1. "summary": A 2-3 sentence factual overview.
2. "attributes": An object with EXACTLY these 30 keys in order:

primary_call_objective, call_objective_achieved, reason_for_non_achievement, customer_action_committed, follow_up_required, follow_up_to_inbound_complaint, customer_receptivity_at_opening, opt_out_expressed, dissatisfaction_with_contact, overall_sentiment, sentiment_arc, emotional_peak_moment, specific_emotions_detected, emotional_intensity_score, expressed_satisfaction, agent_mentioned_generic, substitution_pitch_quality, customer_reaction_generic, reason_resistance_generic, generic_switch_completed, upsell_crosssell_opportunity, upsell_crosssell_attempt, customer_referenced_digital, competitor_mentioned, greeting_quality, active_listening_signals, empathy_markers, closing_quality, agent_handled_objection, negative_agent_behavior_flags

ATTRIBUTE DEFINITIONS (use these decision boundaries):
- substitution_pitch_quality: strong = agent explains at least 2 of: price difference, bioequivalence/same composition, same quality, doctor approval not needed; acceptable = mentions generic but only surface-level; poor = pushes generic without explaining or dismisses concerns. (poor/acceptable/strong/not applicable)
- emotional_intensity_score: low = calm and matter-of-fact; moderate = noticeable emotion but controlled; high = strong language, shouting indicators, crying, extreme distress or gratitude. (low/moderate/high)
- active_listening_signals: present = agent paraphrases customer's issue or confirms specific details; weak = only generic acknowledgments like "okay", "hmm"; absent = agent talks over customer or pushes script without acknowledging responses. (present/weak/absent)
- empathy_markers: yes = agent explicitly acknowledges customer's emotion or situation (e.g. "I understand how frustrating that must be"). Being polite ("sure", "no problem") does NOT count. If yes, quote the phrase. (yes/no)

RULES: Output ONLY JSON. All values flat strings. No extra keys. When uncertain use "Unknown"."""


def get_prompt_for_type(t):
    return OUTBOUND_PROMPT if t == "outbound" else INBOUND_PROMPT


# ─── Google Services ──────────────────────────────────────────

def get_google_credentials(config):
    scopes = [
        "https://www.googleapis.com/auth/spreadsheets",
        "https://www.googleapis.com/auth/drive",
    ]
    if config.get("google_service_account_path"):
        sa_path = config["google_service_account_path"]
        if not Path(sa_path).is_absolute():
            sa_path = SCRIPT_DIR / sa_path
        return Credentials.from_service_account_file(str(sa_path), scopes=scopes)
    elif config.get("google_service_account_json"):
        creds_data = json.loads(config["google_service_account_json"])
        return Credentials.from_service_account_info(creds_data, scopes=scopes)
    return None


def get_services(config):
    creds = get_google_credentials(config)
    if not creds:
        logger.error("No Google credentials found")
        return None, None
    sheets = build("sheets", "v4", credentials=creds, cache_discovery=False)
    drive = build("drive", "v3", credentials=creds, cache_discovery=False)
    return sheets, drive


# ─── Google Drive ─────────────────────────────────────────────

def list_audio_files(drive, folder_id):
    try:
        results = drive.files().list(
            q=f"'{folder_id}' in parents and trashed = false",
            fields="files(id, name, mimeType, size, createdTime)",
            orderBy="createdTime", pageSize=50,
        ).execute()
        return [
            f for f in results.get("files", [])
            if Path(f["name"]).suffix.lower() in AUDIO_EXTENSIONS
            or f.get("mimeType", "") in AUDIO_MIME_TYPES
        ]
    except Exception as e:
        logger.error(f"Error listing folder: {e}")
        return []


def download_file(drive, file_id, filename):
    try:
        req = drive.files().get_media(fileId=file_id)
        tmp_dir = Path(tempfile.gettempdir()) / "call-analyzer"
        tmp_dir.mkdir(parents=True, exist_ok=True)
        filepath = tmp_dir / filename
        with open(filepath, "wb") as f:
            from googleapiclient.http import MediaIoBaseDownload
            dl = MediaIoBaseDownload(f, req)
            done = False
            while not done:
                _, done = dl.next_chunk()
        return filepath
    except Exception as e:
        logger.error(f"Download error: {e}")
        return None


def move_file(drive, file_id, dest_folder_id):
    try:
        f = drive.files().get(fileId=file_id, fields="parents").execute()
        drive.files().update(
            fileId=file_id,
            addParents=dest_folder_id,
            removeParents=",".join(f.get("parents", [])),
        ).execute()
        return True
    except Exception as e:
        logger.error(f"Move error: {e}")
        return False


def find_or_create_folder(drive, name, parent_id):
    try:
        q = f"'{parent_id}' in parents and name='{name}' and mimeType='application/vnd.google-apps.folder' and trashed=false"
        results = drive.files().list(q=q, fields="files(id)").execute()
        if results.get("files"):
            return results["files"][0]["id"]
        meta = {"name": name, "mimeType": "application/vnd.google-apps.folder", "parents": [parent_id]}
        return drive.files().create(body=meta, fields="id").execute()["id"]
    except Exception as e:
        logger.error(f"Folder error: {e}")
        return None


def ensure_processed_folders(drive, config):
    """Create a 'Processed' subfolder INSIDE each Inbound/Outbound folder."""
    for ct in ["inbound", "outbound"]:
        key = f"drive_processed_{ct}_folder_id"
        if config.get(key):
            continue
        parent = config.get(f"drive_{ct}_folder_id")
        if not parent:
            continue
        try:
            proc = find_or_create_folder(drive, "Processed", parent)
            if proc:
                config[key] = proc
                logger.info(f"Processed folder ready inside {ct}: {proc}")
        except Exception as e:
            logger.warning(f"Could not create Processed folder for {ct}: {e}")


# ─── Google Sheets ────────────────────────────────────────────

def ensure_sheet_tab(sheets, sheet_id, call_type):
    name = "Inbound" if call_type == "inbound" else "Outbound"
    headers = META_COLS + get_attrs_for_type(call_type)
    try:
        existing = [s["properties"]["title"] for s in
                    sheets.spreadsheets().get(spreadsheetId=sheet_id).execute().get("sheets", [])]
        if name not in existing:
            sheets.spreadsheets().batchUpdate(
                spreadsheetId=sheet_id,
                body={"requests": [{"addSheet": {"properties": {"title": name}}}]},
            ).execute()
            sheets.spreadsheets().values().update(
                spreadsheetId=sheet_id, range=f"'{name}'!A1",
                valueInputOption="RAW", body={"values": [headers]},
            ).execute()
            logger.info(f"Created '{name}' tab with {len(headers)} headers")
    except Exception as e:
        logger.error(f"Sheet tab error: {e}")
    return name


def append_row(sheets, sheet_id, call_type, metadata, attributes):
    tab = ensure_sheet_tab(sheets, sheet_id, call_type)
    row = [str(metadata.get(c, "")) for c in META_COLS]
    row += [str(attributes.get(c, "Unknown")) for c in get_attrs_for_type(call_type)]
    sheets.spreadsheets().values().append(
        spreadsheetId=sheet_id, range=f"'{tab}'!A1",
        valueInputOption="RAW", insertDataOption="INSERT_ROWS",
        body={"values": [row]},
    ).execute()
    logger.info(f"Row appended to '{tab}'")


# ─── Transcription & Analysis ────────────────────────────────

def transcribe_audio(filepath, config):
    aai.settings.api_key = config["assemblyai_api_key"]
    cfg = aai.TranscriptionConfig(speech_models=["universal-2"], speaker_labels=True, auto_highlights=True)
    transcript = aai.Transcriber().transcribe(str(filepath), config=cfg)
    if transcript.status == aai.TranscriptStatus.error:
        raise RuntimeError(f"Transcription failed: {transcript.error}")
    return {"text": transcript.text or "", "duration_seconds": transcript.audio_duration or 0}


def analyze_transcript(text, call_type, config):
    client = anthropic.Anthropic(api_key=config["anthropic_api_key"])
    msg = client.messages.create(
        model=config.get("claude_model", "claude-sonnet-4-6"),
        max_tokens=4096,
        system="You are an expert transcript analyst. Return ONLY valid JSON with 'summary' and 'attributes' keys. No markdown fences.",
        messages=[{"role": "user", "content": f"## Transcript\n{text}\n\n## Instructions\n{get_prompt_for_type(call_type)}\n\nRespond with JSON."}],
    )
    resp = msg.content[0].text.strip()
    if resp.startswith("```"):
        resp = resp.split("\n", 1)[1].rsplit("```", 1)[0]
    result = json.loads(resp)
    return result.get("summary", ""), result.get("attributes", {})


# ─── Pipeline ─────────────────────────────────────────────────

def fmt_dur(s):
    if not s or s <= 0: return "0s"
    m, s = int(s) // 60, int(s) % 60
    return f"{m}m {s}s" if m else f"{s}s"


def process_file(df, call_type, config, sheets, drive):
    fid, fname = df["id"], df["name"]
    size_mb = round(int(df.get("size", 0)) / 1048576, 2)
    ext = Path(fname).suffix.lstrip(".").lower()

    logger.info(f"Processing: {fname} ({call_type}, {size_mb}MB)")

    logger.info("  Downloading...")
    fp = download_file(drive, fid, fname)
    if not fp: return False

    try:
        logger.info(f"  Transcribing ({ext})...")
        tr = transcribe_audio(fp, config)
        text, dur = tr["text"], tr["duration_seconds"]
        wc = len(text.split())
        if not text.strip():
            logger.warning(f"  Empty transcript — skipping")
            return False
        logger.info(f"  Transcribed: {wc} words, {fmt_dur(dur)}")

        logger.info("  Analyzing with Claude...")
        summary, attrs = analyze_transcript(text, call_type, config)
        logger.info(f"  Analysis: {len(attrs)} attributes")

        logger.info("  Writing to Sheet...")
        now = datetime.now()
        meta = {
            "filename": fname, "call_type": call_type,
            "date": now.strftime("%Y-%m-%d"), "time": now.strftime("%H:%M:%S"),
            "duration_seconds": round(dur), "duration_formatted": fmt_dur(dur),
            "word_count": wc, "audio_format": ext, "file_size_mb": size_mb,
            "summary": summary, "transcript": text,
        }
        append_row(sheets, config["google_sheet_id"], call_type, meta, attrs)

        proc_id = config.get(f"drive_processed_{call_type}_folder_id")
        if proc_id:
            logger.info(f"  Moving to Processed/...")
            move_file(drive, fid, proc_id)

        logger.info(f"  DONE: {fname}")
        return True
    finally:
        if fp and fp.exists(): fp.unlink()


def scan(config, sheets, drive):
    count = 0
    for ct in ["inbound", "outbound"]:
        fid = config.get(f"drive_{ct}_folder_id")
        if not fid: continue
        files = list_audio_files(drive, fid)
        if files:
            logger.info(f"Found {len(files)} {ct} file(s)")
        for f in files:
            try:
                if process_file(f, ct, config, sheets, drive):
                    count += 1
            except Exception as e:
                logger.error(f"  ERROR {f['name']}: {e}")
    return count


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--once", action="store_true", help="Process once and exit")
    parser.add_argument("--interval", type=int, default=30, help="Poll interval seconds")
    args = parser.parse_args()

    config = load_config()
    sheets, drive = get_services(config)
    if not sheets or not drive:
        logger.error("Google services failed. Check credentials.")
        sys.exit(1)

    ensure_processed_folders(drive, config)

    if args.once:
        count = scan(config, sheets, drive)
        logger.info(f"Done. Processed {count} file(s).")
    else:
        logger.info(f"Watching every {args.interval}s. Ctrl+C to stop.")
        while True:
            try:
                n = scan(config, sheets, drive)
                if n: logger.info(f"Batch: {n} file(s)\n")
                time.sleep(args.interval)
            except KeyboardInterrupt:
                logger.info("Stopped.")
                break


if __name__ == "__main__":
    main()
