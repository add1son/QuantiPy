import argparse
import csv
import os
import platform
import shutil
import sqlite3
import tempfile
from datetime import date, datetime, time
from pathlib import Path
from typing import Dict, List, Optional, Tuple

# Microseconds between 1601-01-01 (WebKit) and 1970-01-01 (Unix)
WEBKIT_EPOCH_OFFSET_US = 11_644_473_600 * 1_000_000


def get_browser_paths() -> Dict[str, List[Path]]:
    """Return a map of browser types to their discovered history database paths."""
    system = platform.system()
    home = Path.home()
    paths: Dict[str, List[Path]] = {"chromium": [], "firefox": []}

    if system == "Windows":
        local = Path(os.environ.get("LOCALAPPDATA", ""))
        roaming = Path(os.environ.get("APPDATA", ""))
        chromium_roots = [
            local / "Google/Chrome/User Data",
            local / "Microsoft/Edge/User Data",
            local / "BraveSoftware/Brave-Browser/User Data",
        ]
        firefox_root = roaming / "Mozilla/Firefox/Profiles"
    elif system == "Darwin":
        support = home / "Library/Application Support"
        chromium_roots = [
            support / "Google/Chrome",
            support / "Microsoft Edge",
            support / "BraveSoftware/Brave-Browser",
        ]
        firefox_root = support / "Firefox/Profiles"
    else:  # Linux
        config = home / ".config"
        chromium_roots = [
            config / "google-chrome",
            config / "microsoft-edge",
            config / "BraveSoftware/Brave-Browser",
        ]
        firefox_root = home / ".mozilla/firefox"

    for root in chromium_roots:
        if root.exists():
            paths["chromium"].extend(root.glob("*/History"))

    if firefox_root.exists():
        paths["firefox"].extend(firefox_root.glob("*/places.sqlite"))

    return paths


def copy_sqlite_db(src: Path, temp_dir: Path, index: int) -> Path:
    """Copy the SQLite file and its WAL/SHM companions to bypass browser locks."""
    dst = temp_dir / f"{index}_{src.name}"
    shutil.copy2(src, dst)
    for suffix in ("-wal", "-shm"):
        companion = Path(f"{src}{suffix}")
        if companion.exists():
            shutil.copy2(companion, Path(f"{dst}{suffix}"))
    return dst


def query_chromium(
    db_path: Path,
    start_dt: datetime,
    end_dt: datetime,
    export_date_str: str,
    source_label: str,
) -> List[Tuple[str, str, str, str, str]]:
    """Extract Chromium visits strictly within the start_dt to end_dt window."""
    start_us = int(start_dt.timestamp() * 1_000_000) + WEBKIT_EPOCH_OFFSET_US
    end_us = int(end_dt.timestamp() * 1_000_000) + WEBKIT_EPOCH_OFFSET_US
    local_tz = start_dt.tzinfo

    query = """
        SELECT v.visit_time, u.url, u.title
        FROM visits v
        JOIN urls u ON v.url = u.id
        WHERE v.visit_time BETWEEN ? AND ?
        ORDER BY v.visit_time DESC
    """
    rows = []
    with sqlite3.connect(f"file:{db_path}?mode=ro", uri=True) as conn:
        for visit_time, url, title in conn.execute(query, (start_us, end_us)):
            unix_s = (visit_time - WEBKIT_EPOCH_OFFSET_US) / 1_000_000
            iso_time = datetime.fromtimestamp(unix_s, tz=local_tz).isoformat()
            rows.append((export_date_str, iso_time, source_label, url, title or ""))
    return rows


def query_firefox(
    db_path: Path,
    start_dt: datetime,
    end_dt: datetime,
    export_date_str: str,
    source_label: str,
) -> List[Tuple[str, str, str, str, str]]:
    """Extract Firefox visits strictly within the start_dt to end_dt window."""
    start_us = int(start_dt.timestamp() * 1_000_000)
    end_us = int(end_dt.timestamp() * 1_000_000)
    local_tz = start_dt.tzinfo

    query = """
        SELECT h.visit_date, p.url, p.title
        FROM moz_historyvisits h
        JOIN moz_places p ON h.place_id = p.id
        WHERE h.visit_date BETWEEN ? AND ?
        ORDER BY h.visit_date DESC
    """
    rows = []
    with sqlite3.connect(f"file:{db_path}?mode=ro", uri=True) as conn:
        for visit_date, url, title in conn.execute(query, (start_us, end_us)):
            iso_time = datetime.fromtimestamp(visit_date / 1_000_000, tz=local_tz).isoformat()
            rows.append((export_date_str, iso_time, source_label, url, title or ""))
    return rows


def export_daily_history(output_dir: Path, target_date: Optional[date] = None) -> Path:
    """Export all browser history for a single local calendar day (00:00:00 to 23:59:59)."""
    output_dir.mkdir(parents=True, exist_ok=True)
    local_tz = datetime.now().astimezone().tzinfo
    run_date = target_date or datetime.now(local_tz).date()
    run_date_str = run_date.isoformat()

    start_dt = datetime.combine(run_date, time.min, tzinfo=local_tz)
    end_dt = datetime.combine(run_date, time.max, tzinfo=local_tz)

    all_records: List[Tuple[str, str, str, str, str]] = []
    browser_paths = get_browser_paths()

    with tempfile.TemporaryDirectory() as tmp:
        temp_dir = Path(tmp)
        idx = 0

        for db in browser_paths["chromium"]:
            idx += 1
            source_label = f"{db.parent.parent.parent.name}/{db.parent.name}"
            try:
                copied = copy_sqlite_db(db, temp_dir, idx)
                all_records.extend(query_chromium(copied, start_dt, end_dt, run_date_str, source_label))
            except (OSError, sqlite3.Error) as exc:
                print(f"Skipping {db}: {exc}")

        for db in browser_paths["firefox"]:
            idx += 1
            source_label = f"Firefox/{db.parent.name}"
            try:
                copied = copy_sqlite_db(db, temp_dir, idx)
                all_records.extend(query_firefox(copied, start_dt, end_dt, run_date_str, source_label))
            except (OSError, sqlite3.Error) as exc:
                print(f"Skipping {db}: {exc}")

    # Sort by visit_timestamp_local descending
    all_records.sort(key=lambda r: r[1], reverse=True)
    out_file = output_dir / f"history_{run_date_str}.csv"

    with out_file.open("w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        writer.writerow(["export_date", "visit_timestamp_local", "source_profile", "url", "title"])
        writer.writerows(all_records)

    return out_file


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Export daily browser history.")
    parser.add_argument(
        "--date",
        type=date.fromisoformat,
        help="Optional target date in YYYY-MM-DD format (defaults to today).",
    )
    args = parser.parse_args()

    export_path = export_daily_history(Path.home() / "browser_history_exports", args.date)
    print(f"Exported {args.date or date.today().isoformat()} history to {export_path}")