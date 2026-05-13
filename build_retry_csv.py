"""Build a retry CSV from failed call_uuids across prior jobs.

Reads:
  * All jobs/<id>/*.csv for their `processing_error` column
  * The original uploaded CDR CSV to preserve the full row shape

Writes:
  * retry-<timestamp>.csv in the project root, containing ONLY rows whose
    call_uuid failed in any prior job for the chosen reason(s).

Usage:
  python build_retry_csv.py <original_csv> [reason]

  reason:  credit (default)  → only OpenRouter 402/credit failures
           all               → every failure (download, upload, truncation, etc.)

Then upload the retry CSV through the UI as a fresh job.
"""
from __future__ import annotations

import csv
import datetime as dt
import glob
import sys
from pathlib import Path

HERE = Path(__file__).parent


def classify(err: str) -> str:
    e = (err or "").lower()
    if not e:
        return "ok"
    if e.startswith("skipped:"):
        return "skipped"
    if "credit" in e or "402" in e or "payment" in e:
        return "credit"
    if "upload failed" in e:
        return "assemblyai_upload"
    if "no json object" in e:
        return "gemini_truncation"
    if "download failed" in e or "404" in e:
        return "download_404"
    return "other"


def main() -> int:
    if len(sys.argv) < 2:
        print("usage: python build_retry_csv.py <original_csv> [reason: credit|all]")
        return 2

    src = Path(sys.argv[1]).expanduser().resolve()
    reason_filter = (sys.argv[2] if len(sys.argv) > 2 else "credit").lower()
    if reason_filter not in ("credit", "all"):
        print(f"reason must be 'credit' or 'all', got {reason_filter!r}")
        return 2
    if not src.is_file():
        print(f"not found: {src}")
        return 1

    # Collect uuids + reasons from every job's CSVs
    failed: dict[str, str] = {}  # uuid -> reason
    succeeded: set[str] = set()

    for job_csv in glob.glob(str(HERE / "jobs" / "*" / "*.csv")):
        with open(job_csv, encoding="utf-8") as f:
            for r in csv.DictReader(f):
                u = (r.get("call_uuid") or "").strip()
                if not u:
                    continue
                cat = classify(r.get("processing_error", ""))
                if cat == "ok":
                    succeeded.add(u)
                elif cat in ("skipped",):
                    pass  # don't retry skips
                else:
                    failed[u] = cat

    # Apply reason filter
    if reason_filter == "credit":
        scoped = {u: r for u, r in failed.items() if r == "credit"}
    else:
        scoped = dict(failed)

    # Anything that ever succeeded in ANY job is not a retry candidate
    to_retry = {u: r for u, r in scoped.items() if u not in succeeded}

    print(f"failure filter                    : {reason_filter}")
    print(f"failed in scope (unique)          : {len(scoped)}")
    print(f"... already succeeded elsewhere   : {len(scoped) - len(to_retry)}")
    print(f"remaining to retry                : {len(to_retry)}")

    from collections import Counter
    full_breakdown = Counter(failed.values())
    print(f"\nfull failure breakdown across all jobs:")
    for cat, n in full_breakdown.most_common():
        marker = "←" if (reason_filter == "all" or cat == reason_filter) else " "
        print(f"    {marker} {cat:22}: {n}")

    if not to_retry:
        print("\nNothing to retry.")
        return 0

    # Filter the original CSV to just the retry uuids
    with open(src, encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        headers = reader.fieldnames
        all_rows = list(reader)

    # Match on "Call uuid" header (preserve original casing)
    uuid_col = next((h for h in headers if h.lower().strip() == "call uuid"), None)
    if not uuid_col:
        print(f"could not find 'Call uuid' column in source CSV. Headers: {headers[:10]}...")
        return 1

    picked = [r for r in all_rows if r.get(uuid_col, "").strip() in to_retry]
    print(f"\nmatched in source CSV             : {len(picked)}")

    stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    out = HERE / f"retry-{stamp}.csv"
    with open(out, "w", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, fieldnames=headers)
        w.writeheader()
        w.writerows(picked)

    print(f"\n✓ wrote {out.name} ({len(picked)} rows)")
    print(f"  absolute path: {out}")
    print()
    print("Upload this file through http://127.0.0.1:5000 as a fresh job.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
