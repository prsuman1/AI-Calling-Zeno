"""CSV ingest for the Onextel CDR export format.

Reads a CSV into a list of normalised row dicts keyed by snake_case column
names (see prompts.CSV_HEADER_TO_COL for the mapping). Unknown headers are
dropped silently; missing expected headers yield empty strings.

Public API:
    parse_csv(path) -> (rows: list[dict], warnings: list[str])
    preview_csv(path, limit=5) -> {headers, rows, count, ...}
"""
from __future__ import annotations

import csv
import logging
from pathlib import Path
from typing import Optional

from prompts import CSV_COLS, CSV_HEADER_TO_COL

logger = logging.getLogger(__name__)


def parse_duration_seconds(value: str) -> int:
    """Parse 'H:MM:SS' / 'MM:SS' / 'SS' strings to int seconds. 0 on empty/invalid."""
    if not value:
        return 0
    parts = str(value).strip().split(":")
    try:
        nums = [int(p) for p in parts]
    except ValueError:
        return 0
    if len(nums) == 3:
        h, m, s = nums
    elif len(nums) == 2:
        h, m, s = 0, nums[0], nums[1]
    elif len(nums) == 1:
        h, m, s = 0, 0, nums[0]
    else:
        return 0
    return h * 3600 + m * 60 + s


def _sniff(path: Path) -> csv.Dialect:
    with open(path, "r", encoding="utf-8-sig", newline="") as f:
        sample = f.read(4096)
    try:
        return csv.Sniffer().sniff(sample, delimiters=",;\t|")
    except csv.Error:
        return csv.excel  # default to comma


def _normalise_row(raw: dict) -> dict:
    """Map CSV headers → snake_case columns; fill missing with ''."""
    out = {col: "" for col in CSV_COLS}
    for csv_header, col in CSV_HEADER_TO_COL.items():
        if csv_header in raw:
            v = raw[csv_header]
            out[col] = (v or "").strip() if isinstance(v, str) else ("" if v is None else str(v))
    # normalise call_type to lowercase
    out["call_type"] = (out.get("call_type") or "").strip().lower() or "inbound"
    return out


def parse_csv(path: str | Path) -> tuple[list[dict], list[str]]:
    """Parse the CSV and return (rows, warnings)."""
    path = Path(path)
    if not path.is_file():
        raise FileNotFoundError(str(path))

    warnings: list[str] = []
    dialect = _sniff(path)
    rows: list[dict] = []
    seen_uuids: set[str] = set()

    with open(path, "r", encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f, dialect=dialect)
        headers = reader.fieldnames or []
        if not headers:
            raise ValueError("CSV has no header row")

        unknown = [h for h in headers if h not in CSV_HEADER_TO_COL]
        if unknown:
            warnings.append(f"unknown columns ignored: {unknown}")

        missing = [h for h in CSV_HEADER_TO_COL if h not in headers]
        critical = [h for h in ("Call uuid", "Call Type", "Recording") if h in missing]
        if critical:
            warnings.append(f"CRITICAL missing columns: {critical}")
        elif missing:
            warnings.append(f"missing optional columns: {missing[:5]}{'...' if len(missing) > 5 else ''}")

        for i, raw in enumerate(reader, start=2):  # line 2 = first data row
            row = _normalise_row(raw)
            uuid = row.get("call_uuid", "")
            if not uuid:
                warnings.append(f"row {i}: missing call_uuid — skipped")
                continue
            if uuid in seen_uuids:
                warnings.append(f"row {i}: duplicate call_uuid {uuid} — skipped")
                continue
            seen_uuids.add(uuid)
            rows.append(row)

    logger.info("parsed %s: %d rows, %d warnings", path.name, len(rows), len(warnings))
    return rows, warnings


def preview_csv(path: str | Path, limit: int = 5, min_seconds: int = 30) -> dict:
    """Cheap preview for the UI: counts + a few sample rows.

    Also counts rows that would be skipped because their conversation duration
    is below `min_seconds`.
    """
    rows, warnings = parse_csv(path)
    has_url = sum(1 for r in rows if r.get("recording_url", "").startswith(("http://", "https://")))
    inbound = sum(1 for r in rows if (r.get("call_type") or "").lower() == "inbound")
    outbound = sum(1 for r in rows if (r.get("call_type") or "").lower() == "outbound")
    short = sum(
        1 for r in rows
        if r.get("recording_url", "").startswith(("http://", "https://"))
        and parse_duration_seconds(r.get("duration", "")) < min_seconds
    )
    sample = [
        {
            "call_uuid": r.get("call_uuid", ""),
            "customer_name": r.get("customer_name", ""),
            "customer_number": r.get("customer_number", ""),
            "agent_name": r.get("agent_name", ""),
            "call_type": r.get("call_type", ""),
            "duration": r.get("duration", ""),
            "duration_seconds": parse_duration_seconds(r.get("duration", "")),
            "has_recording": bool(r.get("recording_url", "").startswith(("http://", "https://"))),
        }
        for r in rows[:limit]
    ]
    return {
        "total_rows": len(rows),
        "rows_with_recording": has_url,
        "inbound_count": inbound,
        "outbound_count": outbound,
        "short_calls_count": short,
        "min_seconds": min_seconds,
        "sample": sample,
        "warnings": warnings,
    }


def filterable(rows: list[dict], *,
               only_connected: bool = True,
               only_with_recording: bool = True,
               call_types: Optional[set[str]] = None) -> list[dict]:
    """Apply common filters before kicking off a job."""
    out = []
    for r in rows:
        if only_connected and (r.get("call_status") or "").strip().lower() not in ("connected call", "connected"):
            continue
        if only_with_recording and not (r.get("recording_url") or "").startswith(("http://", "https://")):
            continue
        if call_types is not None and (r.get("call_type") or "").lower() not in call_types:
            continue
        out.append(r)
    return out
