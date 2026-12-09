"""Record contributors from manually or automatically opened gifts."""

import argparse
import csv
import ctypes
import difflib
import hashlib
import io
import json
import os
import queue
import re
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import zipfile
from collections import Counter, defaultdict, deque
from contextlib import contextmanager
from datetime import date, datetime, time as datetime_time, timedelta, timezone
from functools import partial
from pathlib import Path
from urllib.parse import parse_qs, urlsplit


ROOT = Path(__file__).resolve().parent
CONFIG = ROOT / "screen-config.json"
GOOGLE_CONFIG = ROOT / "config.json"
SETTINGS = ROOT / "chest-settings.json"
DATABASE = ROOT / "chests.sqlite3"
SUMMARY_CSV = ROOT / "chest-summary.csv"
SUMMARY_XLSX = ROOT / "chest-summary.xlsx"
MAX_FRAME_AGE = 1.0
SETTLE_SECONDS = 0.4
FRAME_LAG_SECONDS = 0.3
MIN_CONFIDENCE = 65
SUMMARY_RETRY_SECONDS = 5
TIMER_DURATION_SECONDS = 20 * 3600
MEMBERS_SHEET = "Members"
MEMBER_EXACT_MIN_CONFIDENCE = 40
MEMBER_CLOSE_RATIO = 0.8
MEMBER_CLOSE_MARGIN = 0.1
MEMBERS_CACHE = {"key": None, "names": []}


def load_google_config():
    with GOOGLE_CONFIG.open(encoding="utf-8") as file:
        config = json.load(file)
    if not isinstance(config, dict):
        raise ValueError(f"Invalid Google configuration in {GOOGLE_CONFIG}")
    url = config.get("google_sheet_url")
    key_path = config.get("google_credentials_file")
    if not isinstance(url, str) or not isinstance(key_path, str) or not key_path.strip():
        raise ValueError(f"Set google_sheet_url and google_credentials_file in {GOOGLE_CONFIG}")
    parsed = urlsplit(url)
    sheet_id = None
    if parsed.scheme == "https":
        if parsed.netloc.lower() == "docs.google.com":
            match = re.fullmatch(r"/spreadsheets/d/([A-Za-z0-9_-]+)(?:/.*)?", parsed.path)
            sheet_id = match.group(1) if match else None
        elif parsed.netloc.lower() == "drive.google.com":
            match = re.fullmatch(r"/file/d/([A-Za-z0-9_-]+)(?:/.*)?", parsed.path)
            if match:
                sheet_id = match.group(1)
            elif parsed.path == "/open":
                ids = parse_qs(parsed.query).get("id", [])
                if len(ids) == 1 and re.fullmatch(r"[A-Za-z0-9_-]+", ids[0]):
                    sheet_id = ids[0]
    if not sheet_id:
        raise ValueError(f"Invalid Google Sheets or Drive URL in {GOOGLE_CONFIG}")
    credentials = Path(key_path.strip())
    if not credentials.is_absolute():
        credentials = ROOT / credentials
    return sheet_id, credentials


def google_enabled():
    try:
        with SETTINGS.open(encoding="utf-8") as file:
            settings = json.load(file)
    except FileNotFoundError:
        return False
    if not isinstance(settings, dict) or type(settings.get("google_enabled")) is not bool:
        raise ValueError(f"Invalid Google setting in {SETTINGS}")
    return settings["google_enabled"]


def set_google_enabled(enabled):
    if type(enabled) is not bool:
        raise ValueError("Google setting must be true or false")
    with SUMMARY_SYNC.lock:
        temporary_path = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=SETTINGS.parent,
                prefix=".chest-settings-", suffix=".tmp", delete=False
            ) as file:
                temporary_path = Path(file.name)
                json.dump({"google_enabled": enabled}, file, indent=2)
                file.write("\n")
            os.replace(temporary_path, SETTINGS)
        finally:
            if temporary_path is not None and temporary_path.exists():
                temporary_path.unlink()
        MEMBERS_CACHE.update(key=None, names=[])
        SUMMARY_SYNC.failed.discard("Google Sheets")
        SUMMARY_SYNC.failed.discard("Excel")


def connect(path=DATABASE):
    db = sqlite3.connect(path)
    db.execute(
        """CREATE TABLE IF NOT EXISTS openings (
            id INTEGER PRIMARY KEY,
            clicked_at TEXT NOT NULL,
            player TEXT,
            suggestion TEXT,
            confidence REAL,
            problem TEXT,
            screenshot BLOB,
            excluded INTEGER NOT NULL DEFAULT 0
        )"""
    )
    db.execute(
        """CREATE TABLE IF NOT EXISTS remembered_names (
            screenshot BLOB PRIMARY KEY,
            player TEXT NOT NULL
        )"""
    )
    columns = {row[1] for row in db.execute("PRAGMA table_info(openings)")}
    for column, kind in (("report_at", "TEXT"), ("timer_seconds", "INTEGER"),
                         ("timer_problem", "TEXT"), ("timer_screenshot", "BLOB")):
        if column not in columns:
            db.execute(f"ALTER TABLE openings ADD COLUMN {column} {kind}")
    db.commit()
    with db:
        db.execute("BEGIN IMMEDIATE")
        version = db.execute("PRAGMA user_version").fetchone()[0]
        if version == 0:
            rows = db.execute(
                "SELECT id, clicked_at, timer_seconds FROM openings WHERE timer_seconds IS NOT NULL"
            ).fetchall()
            for event_id, clicked_at, seconds in rows:
                try:
                    report_at = timer_report_time(clicked_at, seconds)
                except (ValueError, OverflowError, TypeError) as error:
                    raise ValueError(f"Cannot recalculate timer for record #{event_id}: {error}") from error
                db.execute("UPDATE openings SET report_at = ? WHERE id = ?", (report_at, event_id))
            db.execute("PRAGMA user_version = 1")
        elif version > 1:
            raise RuntimeError(f"Unsupported database version: {version}")
    return db


def player_counts(db):
    return db.execute(
        """SELECT player, COUNT(*) FROM openings
           WHERE player IS NOT NULL AND timer_problem IS NULL AND excluded = 0
           GROUP BY player ORDER BY COUNT(*) DESC, player COLLATE NOCASE"""
    ).fetchall()


def member_names(values):
    names = []
    seen = set()
    for value in values:
        name = str(value).strip() if value is not None else ""
        if name and name.casefold() not in seen:
            seen.add(name.casefold())
            names.append(name)
    if names and names[0].casefold() in ("member", "members", "player", "players", "name", "names"):
        names.pop(0)
    return names


def read_members(path=None):
    """Read the Members sheet; raises OSError if an existing workbook cannot be read."""
    from openpyxl import load_workbook

    path = path or SUMMARY_XLSX
    if not path.exists():
        return []
    try:
        workbook = load_workbook(path, read_only=True, data_only=True)
        try:
            if MEMBERS_SHEET not in workbook.sheetnames:
                return []
            values = [row[0] for row in workbook[MEMBERS_SHEET].iter_rows(max_col=1, values_only=True)]
        finally:
            workbook.close()
    except (zipfile.BadZipFile, KeyError, ValueError) as error:
        raise OSError(f"Could not read the {MEMBERS_SHEET} sheet: {error}") from error
    return member_names(values)


def load_members():
    """Member names for matching; keeps the last good list if the workbook is unreadable."""
    with SUMMARY_SYNC.lock:
        return _load_members()


def _load_members():
    if google_enabled():
        try:
            sheet_id, _ = load_google_config()
        except (OSError, ValueError) as error:
            print(f"Warning: Cannot load Google roster configuration: {error}",
                  file=sys.stderr, flush=True)
            return []
        return MEMBERS_CACHE["names"] if MEMBERS_CACHE["key"] == sheet_id else []
    cache_key = MEMBERS_CACHE["key"]
    local_cached = isinstance(cache_key, tuple) and cache_key[0] == str(SUMMARY_XLSX)
    try:
        stat = SUMMARY_XLSX.stat()
    except OSError:
        return MEMBERS_CACHE["names"] if local_cached else []
    key = (str(SUMMARY_XLSX), stat.st_mtime_ns, stat.st_size)
    if MEMBERS_CACHE["key"] != key:
        try:
            MEMBERS_CACHE.update(names=read_members(), key=key)
        except OSError:
            return MEMBERS_CACHE["names"] if local_cached else []
    return MEMBERS_CACHE["names"]


def match_member(text, members):
    """Return (kind, member) where kind is 'exact' or 'close', or None."""
    folded = text.strip().casefold()
    if not folded or not members:
        return None
    for member in members:
        if member.casefold() == folded:
            return "exact", member
    scores = sorted(
        ((difflib.SequenceMatcher(None, folded, member.casefold()).ratio(), member) for member in members),
        reverse=True,
    )
    runner_up = scores[1][0] if len(scores) > 1 else 0
    if scores[0][0] >= MEMBER_CLOSE_RATIO and scores[0][0] - runner_up >= MEMBER_CLOSE_MARGIN:
        return "close", scores[0][1]
    return None


def daily_counts(db, members):
    canonical = {member.casefold(): member for member in members}
    daily = defaultdict(Counter)
    for event_id, report_at, player in db.execute(
        """SELECT id, COALESCE(report_at, clicked_at), player FROM openings
           WHERE player IS NOT NULL AND timer_problem IS NULL AND excluded = 0"""
    ):
        try:
            timestamp = datetime.fromisoformat(report_at)
        except ValueError as error:
            raise ValueError(f"Invalid timestamp for record #{event_id}: {report_at}") from error
        day = timestamp.date()
        if timestamp.hour < 12:
            day -= timedelta(days=1)
        daily[day][canonical.get(player.casefold(), player)] += 1
    return daily


def daily_rows(members, counts):
    combined = {member: 0 for member in members}
    combined.update(counts)
    return sorted(combined.items(), key=lambda item: (-item[1], item[0].casefold(), item[0]))


def save_daily_workbook(db):
    from openpyxl import Workbook, load_workbook

    members = read_members()
    daily = daily_counts(db, members)

    if SUMMARY_XLSX.exists():
        try:
            workbook = load_workbook(SUMMARY_XLSX)
        except (zipfile.BadZipFile, KeyError, ValueError) as error:
            raise OSError(f"Could not read the existing workbook: {error}") from error
        for name in list(workbook.sheetnames):
            if name == "No records" or re.fullmatch(r"\d{4}-\d{2}-\d{2}", name):
                del workbook[name]
    else:
        workbook = Workbook()
        workbook.remove(workbook.active)
    for day in sorted(daily):
        sheet = workbook.create_sheet(day.isoformat())
        sheet.append(["Player", "Chests"])
        for player, count in daily_rows(members, daily[day]):
            sheet.append([player, count])
            sheet.cell(row=sheet.max_row, column=1).data_type = "s"
    if not daily:
        workbook.create_sheet("No records").append(["Player", "Chests"])

    temporary_path = None
    try:
        with tempfile.NamedTemporaryFile(
            dir=SUMMARY_XLSX.parent, prefix=".chest-summary-", suffix=".xlsx", delete=False
        ) as file:
            temporary_path = Path(file.name)
        workbook.save(temporary_path)
        os.replace(temporary_path, SUMMARY_XLSX)
    finally:
        workbook.close()
        if temporary_path is not None and temporary_path.exists():
            temporary_path.unlink()


def save_google_summary(db, config=None):
    import httplib2
    import google_auth_httplib2
    from google.auth.exceptions import GoogleAuthError
    from google.oauth2 import service_account
    from googleapiclient.discovery import build
    from googleapiclient.errors import HttpError

    try:
        sheet_id, credentials_file = config if config is not None else load_google_config()
        credentials = service_account.Credentials.from_service_account_file(
            str(credentials_file), scopes=["https://www.googleapis.com/auth/spreadsheets"]
        )
        http = google_auth_httplib2.AuthorizedHttp(credentials, http=httplib2.Http(timeout=10))
        api = build("sheets", "v4", http=http, cache_discovery=False).spreadsheets()
        roster = api.values().get(spreadsheetId=sheet_id, range="'Members'!A:A").execute()
        members = member_names(row[0] if row else None for row in roster.get("values", []))
        if not members:
            raise OSError("The Members sheet has no names in column A; reports were not updated")
        MEMBERS_CACHE.update(key=sheet_id, names=members)
        daily = daily_counts(db, members)
        metadata = api.get(spreadsheetId=sheet_id,
                           fields="sheets(properties(sheetId,title))").execute()
        sheets = {sheet["properties"]["title"]: sheet["properties"]["sheetId"]
                  for sheet in metadata["sheets"]}
        days = {day.isoformat(): counts for day, counts in daily.items()}
        for title in sheets:
            if re.fullmatch(r"\d{4}-\d{2}-\d{2}", title):
                days.setdefault(title, {})
        next_id = max(sheets.values(), default=0) + 1
        requests = []
        for title, counts in sorted(days.items()):
            if title not in sheets:
                sheets[title] = next_id
                next_id += 1
                requests.append({"addSheet": {"properties": {"sheetId": sheets[title], "title": title}}})
            values = [("Player", "Chests")] + daily_rows(members, counts)
            rows = [
                {"values": [{"userEnteredValue": {"stringValue": name}},
                            {"userEnteredValue": ({"numberValue": count} if isinstance(count, int)
                                                  else {"stringValue": count})}]}
                for name, count in values
            ]
            requests.append({"updateCells": {
                "range": {"sheetId": sheets[title], "startRowIndex": 0,
                          "startColumnIndex": 0, "endColumnIndex": 2},
                "rows": rows, "fields": "userEnteredValue",
            }})
        if requests:
            api.batchUpdate(spreadsheetId=sheet_id, body={"requests": requests}).execute()
    except HttpError as error:
        raise OSError(f"Google Sheets error {error.resp.status}: {error.reason}") from error
    except (GoogleAuthError, httplib2.HttpLib2Error, ValueError) as error:
        raise OSError(f"Google Sheets connection failed: {error}") from error


def save_csv_summary(db):
    rows = player_counts(db)
    temporary_path = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8-sig", newline="", dir=SUMMARY_CSV.parent,
            prefix=".chest-summary-", suffix=".tmp", delete=False
        ) as file:
            temporary_path = Path(file.name)
            writer = csv.writer(file)
            writer.writerow(["Player", "Chests"])
            writer.writerows(rows)
        os.replace(temporary_path, SUMMARY_CSV)
    finally:
        if temporary_path is not None and temporary_path.exists():
            temporary_path.unlink()


class SummarySync:
    def __init__(self):
        self.failed = set()
        self.lock = threading.RLock()

    def sync(self, db, failed_only=False):
        with self.lock:
            self._sync(db, failed_only)

    def _sync(self, db, failed_only):
        if google_enabled():
            destination = ("Google Sheets", GOOGLE_CONFIG, save_google_summary)
        else:
            destination = ("Excel", SUMMARY_XLSX, save_daily_workbook)
        self.failed.discard("Excel" if destination[0] == "Google Sheets" else "Google Sheets")
        for kind, path, writer in (
            ("CSV", SUMMARY_CSV, save_csv_summary),
            destination,
        ):
            if failed_only and kind not in self.failed:
                continue
            try:
                writer(db)
            except OSError as error:
                if kind not in self.failed:
                    print(
                        f"Warning: Could not update {kind} summary {path}: {error}. "
                        "Records remain in the database. Check access or close the file; "
                        "the watcher will retry, or run report later.",
                        file=sys.stderr, flush=True,
                    )
                self.failed.add(kind)
            else:
                if kind in self.failed:
                    print(f"{kind} summary updated: {path}", flush=True)
                    self.failed.remove(kind)


SUMMARY_SYNC = SummarySync()


def save_summary(db):
    SUMMARY_SYNC.sync(db)


def cursor_position():
    class Point(ctypes.Structure):
        _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]

    point = Point()
    if not ctypes.windll.user32.GetCursorPos(ctypes.byref(point)):
        raise OSError("Could not read the mouse position")
    return [point.x, point.y]


def rectangle(prompt, capture=None):
    if capture is not None:
        first = capture(f"{prompt}\nMove the mouse to the TOP-LEFT corner.")
        second = capture(f"{prompt}\nMove the mouse to the BOTTOM-RIGHT corner.")
    else:
        print(prompt)
        input("Place the mouse at the top-left corner and press Enter here: ")
        first = cursor_position()
        input("Place the mouse at the bottom-right corner and press Enter here: ")
        second = cursor_position()
    if first[0] >= second[0] or first[1] >= second[1]:
        raise ValueError("The bottom-right corner must be below and to the right of the top-left corner")
    return first + second


def configure(capture=None):
    if sys.platform != "win32":
        raise RuntimeError("Screen calibration is supported only on Windows")
    if capture is None:
        print("Keep the gift list visible and position this console so it does not cover it.")
        print("Move the mouse over the game without clicking; press Enter on the keyboard.")
    name = rectangle("Select a narrow box around ONLY the first gift's contributor name, excluding 'From:'.", capture)
    button = rectangle("Select a box around ONLY the Open button for that same first gift.", capture)
    timer = rectangle("Select a box around ONLY that gift's countdown text, excluding the hourglass icon.", capture)
    config = {"name": name, "button": button, "timer": timer}
    validate_config(config)
    CONFIG.write_text(json.dumps(config, indent=2) + "\n", encoding="utf-8")
    print(f"Saved calibration to {CONFIG}")


def validate_config(config):
    for key in ("name", "button", "timer"):
        rect = config.get(key)
        if (not isinstance(rect, list) or len(rect) != 4
                or any(type(value) is not int for value in rect)
                or rect[0] >= rect[2] or rect[1] >= rect[3]):
            raise ValueError(f"Invalid {key} rectangle in {CONFIG}; run configure again")
    name, button = config["name"], config["button"]
    if (name[0] < button[2] and button[0] < name[2]
            and name[1] < button[3] and button[1] < name[3]):
        raise ValueError(
            "The name and Open button regions overlap. Run configure again and select "
            "only the first gift's name and Open button, not the entire gift window"
        )
    timer = config["timer"]
    for label, rect in (("name", name), ("Open button", button)):
        if timer[0] < rect[2] and rect[0] < timer[2] and timer[1] < rect[3] and rect[1] < timer[3]:
            raise ValueError(f"The timer and {label} regions overlap. Run configure again.")


def load_config():
    with CONFIG.open(encoding="utf-8") as file:
        config = json.load(file)
    validate_config(config)
    return config


class Observer:
    def __init__(self, button, events):
        self.button = button
        self.events = events
        self.lock = threading.Lock()
        self.frames = deque(maxlen=20)
        self.last_click = 0.0

    def update_frame(self, image, captured_at, timer_image=None):
        with self.lock:
            self.frames.append((captured_at, image, timer_image))

    def click(self, x, y, is_left, pressed):
        left, top, right, bottom = self.button
        if not pressed or not is_left or not (left <= x < right and top <= y < bottom):
            return
        now = time.monotonic()
        with self.lock:
            # A grab that began just before the click can already show the game's reaction
            # (for the last chest, an empty list), so prefer a frame that predates the click.
            usable = [frame for frame in self.frames if frame[0] <= now - FRAME_LAG_SECONDS]
            chosen = usable[-1] if usable else (self.frames[0] if self.frames else None)
            captured_at, image, timer_image = chosen if chosen else (0.0, None, None)
            previous_click = self.last_click
            self.last_click = now
        problem = None
        if image is None:
            problem = "No screen image was available before the click"
        elif now - captured_at > MAX_FRAME_AGE:
            problem = "Screen image was too old at the time of the click"
        elif captured_at < previous_click + SETTLE_SECONDS:
            problem = "Clicked too soon after the previous opening"
        self.events.put(("click", datetime.now().astimezone().isoformat(timespec="seconds"),
                         image, problem, timer_image))


def recognize(image, languages="eng"):
    from PIL import ImageOps, ImageFilter
    import pytesseract
    from pytesseract import Output

    image = ImageOps.grayscale(image)
    image = ImageOps.autocontrast(image)
    image = image.resize((image.width * 4, image.height * 4))
    image = image.filter(ImageFilter.MedianFilter(3))
    image = ImageOps.expand(image, border=32, fill="white")

    def read(lang):
        result = pytesseract.image_to_data(image, lang=lang, config="--psm 7", output_type=Output.DICT)
        words = []
        confidences = []
        for text, confidence in zip(result["text"], result["conf"]):
            text = text.strip()
            if text:
                words.append(text)
                confidences.append(float(confidence))
        return " ".join(words), min(confidences) if confidences else None

    text, confidence = read(languages)
    if languages != "eng":
        english, _ = read("eng")
        if text != english:
            return text, confidence, "Multilingual and English OCR disagree; verify the name"
    return text, confidence, None


def installed_languages(executable):
    result = subprocess.run(
        [executable, "--list-langs"], capture_output=True, text=True, encoding="utf-8"
    )
    if result.returncode:
        raise RuntimeError(f"Could not list Tesseract languages: {result.stderr.strip()}")
    return {line.strip().replace("\\", "/") for line in result.stdout.splitlines()[1:] if line.strip()}


def configure_ocr(languages, tessdata_dir):
    import pytesseract

    if tessdata_dir is not None:
        if not tessdata_dir.is_dir():
            raise ValueError("Tesseract data directory does not exist: " + str(tessdata_dir))
        os.environ["TESSDATA_PREFIX"] = str(tessdata_dir.resolve())
    try:
        pytesseract.get_tesseract_version()
        available = installed_languages(pytesseract.pytesseract.tesseract_cmd)
    except (OSError, RuntimeError) as error:
        raise RuntimeError("Tesseract is unavailable; install it and add it to PATH") from error
    requested = languages.split("+")
    if any(not name for name in requested):
        raise ValueError("OCR languages must be nonempty names separated by +")
    missing = (set(requested) | {"eng"}) - available
    if missing:
        raise ValueError(f"Missing Tesseract language data: {', '.join(sorted(missing))}")
    return partial(recognize, languages=languages)


def image_bytes(image):
    if image is None:
        return None
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    return buffer.getvalue()


def read_name(db, image, ocr):
    known = db.execute(
        "SELECT player FROM remembered_names WHERE screenshot = ?", (image_bytes(image),)
    ).fetchone()
    if known is not None:
        return known[0], None, None, None
    try:
        suggestion, confidence, problem = ocr(image)
    except (OSError, RuntimeError, ValueError) as error:
        return None, None, None, f"OCR failed: {error}"
    if not suggestion:
        problem = "OCR found no player name"
    elif not problem and (confidence is None or confidence < MIN_CONFIDENCE):
        problem = "OCR confidence was too low"
    match = match_member(suggestion, load_members()) if suggestion else None
    if match:
        kind, member = match
        if kind == "exact" and confidence is not None and confidence >= MEMBER_EXACT_MIN_CONFIDENCE:
            return member, member, confidence, None
        if kind == "close" and not problem:
            return member, member, confidence, None
        suggestion = member
    return suggestion if not problem else None, suggestion or None, confidence, problem


def recognize_timer(image):
    from PIL import ImageOps
    import pytesseract
    from pytesseract import Output

    image = ImageOps.autocontrast(ImageOps.grayscale(image))
    image = image.resize((image.width * 4, image.height * 4))
    image = ImageOps.expand(image, border=32, fill="white")
    result = pytesseract.image_to_data(image, lang="eng", config="--psm 7", output_type=Output.DICT)
    words = [(text.strip(), float(confidence)) for text, confidence in zip(result["text"], result["conf"])
             if text.strip()]
    text = " ".join(word for word, _ in words)
    if not words or min(confidence for _, confidence in words) < MIN_CONFIDENCE:
        raise ValueError(f"Timer OCR confidence too low ({text or 'no text'})")
    return parse_timer(text)


def parse_timer(text):
    text = text.strip()
    clock = re.fullmatch(r"([0-9]{1,2}):([0-5][0-9]):([0-5][0-9])", text)
    units = re.fullmatch(r"([0-9]{1,2})\s*h\s*([0-5]?[0-9])\s*m", text, re.IGNORECASE)
    if clock:
        hours, minutes, seconds = map(int, clock.groups())
    elif units:
        hours, minutes = map(int, units.groups())
        seconds = 0
    else:
        raise ValueError(f"Invalid timer reading: {text}")
    total = hours * 3600 + minutes * 60 + seconds
    if total > TIMER_DURATION_SECONDS:
        raise ValueError(f"Timer exceeds 20 hours: {text}")
    return total


def timer_report_time(clicked_at, seconds):
    if not isinstance(seconds, int) or not 0 <= seconds <= TIMER_DURATION_SECONDS:
        raise ValueError("Timer must be between zero and 20 hours")
    timestamp = datetime.fromisoformat(clicked_at)
    if timestamp.tzinfo is None:
        raise ValueError("Click timestamp has no timezone")
    elapsed = TIMER_DURATION_SECONDS - seconds
    return (timestamp.astimezone(timezone.utc) - timedelta(seconds=elapsed)).astimezone().isoformat(timespec="seconds")


def record_click(db, clicked_at, image, problem, ocr=recognize, timer_image=None, timer_ocr=None):
    name_bytes = image_bytes(image)
    timer_bytes = image_bytes(timer_image)
    cursor = db.execute(
        """INSERT INTO openings (clicked_at, problem, screenshot, timer_problem, timer_screenshot)
           VALUES (?, ?, ?, ?, ?)""",
        (clicked_at, problem or "OCR not completed", name_bytes,
         "Timer OCR not completed" if timer_ocr is not None else None, timer_bytes),
    )
    db.commit()
    event_id = cursor.lastrowid
    if timer_ocr is not None:
        try:
            if problem:
                raise ValueError("The captured frame may not match the clicked gift")
            if timer_image is None:
                raise ValueError("No timer image was captured")
            seconds = timer_ocr(timer_image)
            db.execute(
                "UPDATE openings SET report_at = ?, timer_seconds = ?, timer_problem = NULL WHERE id = ?",
                (timer_report_time(clicked_at, seconds), seconds, event_id),
            )
        except (OSError, RuntimeError, ValueError) as error:
            timer_problem = str(error)
            db.execute("UPDATE openings SET timer_problem = ? WHERE id = ?", (timer_problem, event_id))
            print(f"#{event_id}: Timer needs review: {timer_problem}.",
                  file=sys.stderr, flush=True)
        db.commit()
    if problem:
        save_summary(db)
        return event_id, None, problem
    player, suggestion, confidence, problem = read_name(db, image, ocr)
    db.execute(
        "UPDATE openings SET player = ?, suggestion = ?, confidence = ?, problem = ? WHERE id = ?",
        (player, suggestion or None, confidence, problem, event_id),
    )
    db.commit()
    save_summary(db)
    return event_id, player, problem


def print_record_result(db, event_id, player, problem, on_review=None):
    timer_problem = db.execute("SELECT timer_problem FROM openings WHERE id = ?", (event_id,)).fetchone()[0]
    if problem or timer_problem:
        issues = "; ".join(issue for issue in (problem, timer_problem) if issue)
        print(f"#{event_id}: REVIEW - {issues}", flush=True)
        if on_review is not None:
            on_review(event_id, player, problem, timer_problem)
    else:
        print(f"#{event_id}: {player}", flush=True)


def process_events(db, events, ocr, timer_ocr=None, halt=None, on_review=None):
    while halt is None or not halt.is_set():
        try:
            event = events.get(timeout=SUMMARY_RETRY_SECONDS)
        except queue.Empty:
            if SUMMARY_SYNC.failed:
                SUMMARY_SYNC.sync(db, failed_only=True)
            continue
        if event[0] == "error":
            raise RuntimeError(f"Screen capture failed: {event[1]}")
        _, clicked_at, image, problem, timer_image = event
        event_id, player, problem = record_click(
            db, clicked_at, image, problem, ocr=ocr, timer_image=timer_image, timer_ocr=timer_ocr
        )
        print_record_result(db, event_id, player, problem, on_review)


@contextmanager
def tracker_lock(prefix="ChestStats", busy="Another watcher or automation is running. Stop it first."):
    if sys.platform != "win32":
        raise RuntimeError("Watching and automation are supported only on Windows")
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateMutexW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
    kernel.CreateMutexW.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.CloseHandle.restype = wintypes.BOOL
    digest = hashlib.sha256(str(DATABASE).casefold().encode("utf-8")).hexdigest()
    ctypes.set_last_error(0)
    handle = kernel.CreateMutexW(None, False, f"Local\\{prefix}-" + digest)
    if not handle:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        if ctypes.get_last_error() == 183:
            raise RuntimeError(busy)
        yield
    finally:
        if not kernel.CloseHandle(handle):
            raise ctypes.WinError(ctypes.get_last_error())


def ocr_words(image):
    from PIL import ImageOps
    import pytesseract
    from pytesseract import Output

    image = image.resize((image.width * 4, image.height * 4))
    image = ImageOps.expand(image, border=32, fill="white")
    result = pytesseract.image_to_data(image, lang="eng", config="--psm 7", output_type=Output.DICT)
    return [(text.strip(), float(confidence)) for text, confidence in zip(result["text"], result["conf"])
            if text.strip()]


def bright_text_ocr(image):
    from PIL import ImageOps

    return ocr_words(ImageOps.grayscale(image).point(lambda pixel: 0 if pixel > 180 else 255))


def is_open_button(image):
    width, height = image.size
    center = image.crop((width // 5, height // 5, width - width // 5, height - height // 5))
    words = bright_text_ocr(center)
    return len(words) == 1 and words[0][0].casefold() == "open" and words[0][1] >= MIN_CONFIDENCE


def capture_auto_frame(config):
    from PIL import ImageGrab

    boxes = {key: config[key] for key in ("name", "timer", "button")}
    left = min(box[0] for box in boxes.values())
    top = min(box[1] for box in boxes.values())
    right = max(box[2] for box in boxes.values())
    bottom = max(box[3] for box in boxes.values())
    frame = ImageGrab.grab(bbox=(left, top, right, bottom), all_screens=True)
    return {
        key: frame.crop((box[0] - left, box[1] - top, box[2] - left, box[3] - top))
        for key, box in boxes.items()
    }


def game_window_at_button(button):
    from ctypes import wintypes

    class Point(ctypes.Structure):
        _fields_ = [("x", wintypes.LONG), ("y", wintypes.LONG)]

    user = ctypes.WinDLL("user32", use_last_error=True)
    user.WindowFromPoint.argtypes = [Point]
    user.WindowFromPoint.restype = wintypes.HWND
    user.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
    user.GetAncestor.restype = wintypes.HWND
    x, y = (button[0] + button[2]) // 2, (button[1] + button[3]) // 2
    handle = user.WindowFromPoint(Point(x, y))
    root = user.GetAncestor(handle, 2) if handle else None
    if not root:
        raise RuntimeError("No window was found at the configured Open button")
    return root


def game_is_foreground(handle, button):
    from ctypes import wintypes

    user = ctypes.WinDLL("user32", use_last_error=True)
    user.GetForegroundWindow.restype = wintypes.HWND
    return user.GetForegroundWindow() == handle and game_window_at_button(button) == handle


def prompt_with_stop(prompt, stop):
    import msvcrt

    print(prompt, end="", flush=True)
    characters = []
    extended = False
    high_surrogate = None
    while not stop.is_set():
        if not msvcrt.kbhit():
            stop.wait(0.05)
            continue
        char = msvcrt.getwch()
        if extended:
            extended = False
            continue
        if char in ("\x00", "\xe0"):
            extended = True
        elif char == "\r":
            print()
            return "".join(characters).strip()
        elif char == "\x03":
            raise KeyboardInterrupt
        elif char == "\x1a":
            raise RuntimeError("Console input was closed")
        elif char == "\b":
            if high_surrogate is not None:
                high_surrogate = None
            elif characters:
                characters.pop()
                print("\b \b", end="", flush=True)
        elif 0xD800 <= ord(char) <= 0xDBFF:
            high_surrogate = char
        elif 0xDC00 <= ord(char) <= 0xDFFF and high_surrogate is not None:
            char = chr(0x10000 + ((ord(high_surrogate) - 0xD800) << 10) + ord(char) - 0xDC00)
            high_surrogate = None
            characters.append(char)
            print(char, end="", flush=True)
        elif char.isprintable():
            high_surrogate = None
            characters.append(char)
            print(char, end="", flush=True)
    print()
    return ""


def automate_loop(db, capture, name_ocr, timer_ocr, button_visible,
                  prepare, click, stop, ready, prompt, wait):
    while not stop.is_set():
        frame = capture()
        if not button_visible(frame["button"]):
            print("Finished: no readable Open button (the list is empty or obscured).")
            return
        player, suggestion, _, problem = read_name(db, frame["name"], name_ocr)
        if problem:
            print(f"Name needs input: {problem}; OCR suggestion: {suggestion or '(none)'}")
            player = prompt(f"{problem}. I read: {suggestion or '(nothing)'}\n"
                            "Enter the player name (or press Enter to stop): ", stop)
            if not player or stop.is_set():
                return
        try:
            seconds = timer_ocr(frame["timer"])
        except (OSError, RuntimeError, ValueError) as error:
            print(f"Timer needs input: {error}")
            while not stop.is_set():
                text = prompt(f'{error}\nEnter the timer, e.g. "9h 37m" (or press Enter to stop): ', stop)
                if not text or stop.is_set():
                    return
                try:
                    seconds = parse_timer(text)
                    break
                except ValueError as invalid:
                    print(f"Invalid timer: {invalid}", file=sys.stderr)
            else:
                return
        if stop.is_set() or not ready(stop):
            return
        prepare()
        if wait(stop, 0.2):
            return
        current = capture()
        if (not button_visible(current["button"])
                or image_bytes(current["name"]) != image_bytes(frame["name"])
                or image_bytes(current["timer"]) != image_bytes(frame["timer"])):
            print("Stopped: the gift or screen changed before the click; nothing was opened.")
            return
        if stop.is_set():
            return
        clicked_at = datetime.now().astimezone().isoformat(timespec="seconds")
        cursor = db.execute(
            """INSERT INTO openings (clicked_at, suggestion, problem, screenshot, timer_screenshot,
                                     timer_seconds, report_at)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (clicked_at, player, "Automatic click not completed", image_bytes(frame["name"]),
             image_bytes(frame["timer"]), seconds, timer_report_time(clicked_at, seconds)),
        )
        db.commit()
        event_id = cursor.lastrowid
        if stop.is_set():
            db.execute("UPDATE openings SET excluded = 1, problem = ? WHERE id = ?",
                       ("Stopped before automatic click", event_id))
            db.commit()
            return
        try:
            click()
        except (OSError, RuntimeError, ValueError) as error:
            save_summary(db)
            raise RuntimeError(f"Automatic click failed; record #{event_id} remains in review: {error}") from error
        db.execute("UPDATE openings SET player = ?, problem = NULL WHERE id = ?", (player, event_id))
        db.commit()
        save_summary(db)
        print(f"#{event_id}: {player}", flush=True)
        deadline = time.monotonic() + 5
        advanced = False
        while not stop.is_set() and time.monotonic() < deadline:
            if wait(stop, 0.3):
                return
            try:
                after = capture()
            except (OSError, RuntimeError, ValueError):
                continue
            if (not button_visible(after["button"])
                    or image_bytes(after["name"]) != image_bytes(frame["name"])
                    or image_bytes(after["timer"]) != image_bytes(frame["timer"])):
                advanced = True
                break
        if not advanced:
            if not stop.is_set():
                print(f"Stopped: the list did not change after the click. #{event_id} was counted; "
                      f"check the game and run discard {event_id} if it did not open.", file=sys.stderr)
            return
        if wait(stop, 1):
            return


def automate(languages="eng", tessdata_dir=None, stop=None, prompt=None):
    if sys.platform != "win32":
        raise RuntimeError("Automation is supported only on Windows")
    from pynput import keyboard, mouse

    if prompt is None:
        if not sys.stdin.isatty():
            raise RuntimeError("Automatic mode requires an interactive Windows console")
        prompt = prompt_with_stop
    config = load_config()
    ocr = configure_ocr(languages, tessdata_dir)
    button = config["button"]
    handle = game_window_at_button(button)
    if stop is None:
        stop = threading.Event()
    listener = keyboard.Listener(on_press=lambda key: stop.set() if key == keyboard.Key.f8 else None)
    listener.start()
    listener.wait()
    controller = mouse.Controller()
    position = ((button[0] + button[2]) // 2, (button[1] + button[3]) // 2)

    def ready(stopped):
        if game_is_foreground(handle, button):
            return not stopped.is_set()
        print("Focus the game window. Press F8 at any time to stop.", flush=True)
        deadline = time.monotonic() + 30
        while not stopped.is_set() and time.monotonic() < deadline:
            if not listener.is_alive():
                raise RuntimeError("Emergency-stop listener stopped unexpectedly")
            if game_is_foreground(handle, button):
                return True
            stopped.wait(0.1)
        if not stopped.is_set():
            print("Stopped: the game window was not focused within 30 seconds.", file=sys.stderr)
        return False

    def prepare():
        if not listener.is_alive() or not game_is_foreground(handle, button) or stop.is_set():
            raise RuntimeError("Game focus or emergency-stop listener was lost before the click")
        controller.position = position

    def click():
        if (stop.is_set() or not listener.is_alive() or not game_is_foreground(handle, button)
                or controller.position != position):
            raise RuntimeError("Game focus, mouse position, or emergency stop changed before the click")
        controller.click(mouse.Button.left)

    try:
        print("Automatic mode: F8 is the emergency stop. Do not run an older watcher.")
        print("Processing the currently selected gift list.", flush=True)
        with connect() as db:
            save_summary(db)
            if ready(stop):
                automate_loop(
                    db, lambda: capture_auto_frame(config), ocr, recognize_timer, is_open_button,
                    prepare, click, stop, ready, prompt,
                    lambda event, seconds: event.wait(seconds),
                )
    except KeyboardInterrupt:
        stop.set()
        print("\nStopped by Ctrl+C.")
    finally:
        listener.stop()
        listener.join()
        if stop.is_set():
            print("Emergency stop activated; no further clicks will be made.")


def watch(languages="eng", tessdata_dir=None, halt=None, on_review=None):
    if sys.platform != "win32":
        raise RuntimeError("Watching is supported only on Windows")
    from PIL import ImageGrab
    from pynput import mouse

    config = load_config()
    ocr = configure_ocr(languages, tessdata_dir)

    events = queue.Queue()
    observer = Observer(config["button"], events)
    stop = threading.Event()
    ready = threading.Event()

    def capture():
        while not stop.is_set():
            try:
                # Timestamp the start so a frame captured during a click is not treated as fresh.
                started = time.monotonic()
                name, timer = config["name"], config["timer"]
                left, top = min(name[0], timer[0]), min(name[1], timer[1])
                right, bottom = max(name[2], timer[2]), max(name[3], timer[3])
                frame = ImageGrab.grab(bbox=(left, top, right, bottom), all_screens=True)
                image = frame.crop((name[0] - left, name[1] - top, name[2] - left, name[3] - top))
                timer_image = frame.crop((timer[0] - left, timer[1] - top,
                                          timer[2] - left, timer[3] - top))
                observer.update_frame(image, started, timer_image)
                ready.set()
            except (OSError, ValueError) as error:
                events.put(("error", str(error)))
                ready.set()
                return
            stop.wait(0.15)

    worker = threading.Thread(target=capture, daemon=True)
    worker.start()
    listener = None
    try:
        if not ready.wait(10):
            raise RuntimeError("Screen capture did not start within 10 seconds")
        if not observer.frames:
            kind, message = events.get_nowait()
            raise RuntimeError(f"Screen capture failed: {message}")
        listener = mouse.Listener(
            on_click=lambda x, y, button, pressed: observer.click(
                x, y, button == mouse.Button.left, pressed
            )
        )
        listener.start()
        listener.wait()
        print("Watching. Open gifts manually; wait at least a second between clicks.")
        print("Press Ctrl+C in this console to stop. Clicks are attempts, not verified openings.")
        with connect() as db:
            save_summary(db)
            process_events(db, events, ocr, recognize_timer, halt, on_review)
    except KeyboardInterrupt:
        print("\nStopping; saving queued clicks...")
    finally:
        if listener is not None:
            listener.stop()
            listener.join()
        stop.set()
        worker.join(timeout=3)
        with connect() as db:
            while not events.empty():
                event = events.get_nowait()
                if event[0] == "click":
                    _, clicked_at, image, problem, timer_image = event
                    event_id, player, problem = record_click(
                        db, clicked_at, image, problem, ocr=ocr,
                        timer_image=timer_image, timer_ocr=recognize_timer
                    )
                    print_record_result(db, event_id, player, problem, on_review)
                else:
                    print(f"Screen capture failed: {event[1]}", file=sys.stderr)


def report(db):
    rows = player_counts(db)
    save_summary(db)
    pending = db.execute(
        "SELECT COUNT(*) FROM openings WHERE (player IS NULL OR timer_problem IS NOT NULL) AND excluded = 0"
    ).fetchone()[0]
    total = sum(count for _, count in rows)
    print("Player\tChests")
    for player, count in rows:
        print(f"{player}\t{count}")
    print(f"\nRecorded: {total}; players: {len(rows)}; awaiting review: {pending}")


def review(db):
    rows = db.execute(
        """SELECT id, clicked_at, player, suggestion, problem, timer_problem FROM openings
           WHERE (player IS NULL OR timer_problem IS NOT NULL) AND excluded = 0 ORDER BY id"""
    ).fetchall()
    if not rows:
        print("No clicks need review.")
    for event_id, clicked_at, player, suggestion, problem, timer_problem in rows:
        issues = "; ".join(issue for issue in (problem, timer_problem) if issue)
        print(f"#{event_id} {clicked_at} | player: {player or '(unresolved)'} "
              f"| suggestion: {suggestion or '(none)'} | {issues}")


def history(db):
    rows = db.execute(
        """SELECT id, clicked_at, player, suggestion, problem, excluded,
                  report_at, timer_seconds, timer_problem FROM openings ORDER BY id"""
    )
    for event_id, clicked_at, player, suggestion, problem, excluded, report_at, timer_seconds, timer_problem in rows:
        status = "excluded" if excluded else (player or f"REVIEW: {problem}")
        timer_info = (f" | timer: {timer_seconds}s | report time: {report_at}" if timer_seconds is not None
                      else f" | timer unavailable: {timer_problem}" if timer_problem
                      else f" | report time: {report_at}" if report_at else "")
        print(f"#{event_id} {clicked_at} | {status} | OCR: {suggestion or '(none)'}{timer_info}")


def change_record(db, event_id, player=None, exclude=False, remember=False):
    if player is not None:
        player = player.strip()
        if not player:
            raise ValueError("Player name cannot be empty")
        if remember:
            row = db.execute(
                "SELECT screenshot, problem FROM openings WHERE id = ?", (event_id,)
            ).fetchone()
            if row is None:
                raise ValueError(f"No record with ID {event_id}")
            if row[0] is None:
                raise ValueError(f"No screen image was captured for #{event_id}")
            if row[1] in (
                "Screen image was too old at the time of the click",
                "Clicked too soon after the previous opening",
            ):
                raise ValueError(f"The screen image for #{event_id} may not match the clicked gift")
            db.execute(
                """INSERT INTO remembered_names (screenshot, player) VALUES (?, ?)
                   ON CONFLICT(screenshot) DO UPDATE SET player = excluded.player""",
                (row[0], player),
            )
        result = db.execute(
            "UPDATE openings SET player = ?, problem = NULL, excluded = 0 WHERE id = ?",
            (player, event_id),
        )
    else:
        result = db.execute("UPDATE openings SET excluded = 1 WHERE id = ?", (event_id,))
    if not result.rowcount:
        raise ValueError(f"No record with ID {event_id}")
    db.commit()
    save_summary(db)
    print(f"Updated #{event_id}.")


def set_timer_or_day(db, event_id, timer=None, day=None):
    row = db.execute("SELECT clicked_at FROM openings WHERE id = ?", (event_id,)).fetchone()
    if row is None:
        raise ValueError(f"No record with ID {event_id}")
    if timer is not None:
        seconds = parse_timer(timer)
        report_at = timer_report_time(row[0], seconds)
    else:
        seconds = None
        report_at = datetime.combine(date.fromisoformat(day), datetime_time(12)).astimezone().isoformat(timespec="seconds")
    db.execute(
        "UPDATE openings SET report_at = ?, timer_seconds = ?, timer_problem = NULL WHERE id = ?",
        (report_at, seconds, event_id),
    )
    db.commit()
    save_summary(db)
    print(f"Updated #{event_id}.")


def export_image(db, event_id, path, timer=False):
    column = "timer_screenshot" if timer else "screenshot"
    row = db.execute(f"SELECT {column} FROM openings WHERE id = ?", (event_id,)).fetchone()
    if row is None:
        raise ValueError(f"No record with ID {event_id}")
    if row[0] is None:
        raise ValueError(f"No {'timer' if timer else 'screen'} image was captured for #{event_id}")
    with open(path, "xb") as file:
        file.write(row[0])
    print(f"Saved image to {path}")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("configure", "report", "review", "history"):
        commands.add_parser(name)
    watcher = commands.add_parser("watch")
    watcher.add_argument("--languages", default="eng", help="Tesseract models separated by + (default: eng)")
    watcher.add_argument("--tessdata-dir", type=Path, help="Directory containing Tesseract language data")
    automatic = commands.add_parser("auto", help="Open the selected gift list automatically")
    automatic.add_argument("--languages", default="eng", help="Tesseract models separated by + (default: eng)")
    automatic.add_argument("--tessdata-dir", type=Path, help="Directory containing Tesseract language data")
    assign = commands.add_parser("assign", help="Set or correct a contributor name")
    assign.add_argument("id", type=int)
    assign.add_argument("player")
    remember = commands.add_parser("remember", help="Assign a name and remember that exact image")
    remember.add_argument("id", type=int)
    remember.add_argument("player")
    discard = commands.add_parser("discard", help="Exclude a click that did not open a gift")
    discard.add_argument("id", type=int)
    image = commands.add_parser("image", help="Save a recorded name crop for review")
    image.add_argument("id", type=int)
    image.add_argument("path")
    image.add_argument("--timer", action="store_true", help="Export the countdown crop instead of the name")
    set_timer = commands.add_parser("set-timer", help="Correct the displayed countdown")
    set_timer.add_argument("id", type=int)
    set_timer.add_argument("timer", help='Countdown, e.g. "9h 37m" or "09:37:00"')
    set_day = commands.add_parser("set-day", help="Set the noon-period start date")
    set_day.add_argument("id", type=int)
    set_day.add_argument("day", help="Period start date, YYYY-MM-DD")
    args = parser.parse_args(argv)
    if args.command == "configure":
        configure()
    elif args.command == "watch":
        with tracker_lock():
            watch(args.languages, args.tessdata_dir)
    elif args.command == "auto":
        with tracker_lock():
            automate(args.languages, args.tessdata_dir)
    else:
        with connect() as db:
            if args.command == "report":
                report(db)
            elif args.command == "review":
                review(db)
            elif args.command == "history":
                history(db)
            elif args.command == "assign":
                change_record(db, args.id, player=args.player)
            elif args.command == "remember":
                change_record(db, args.id, player=args.player, remember=True)
            elif args.command == "discard":
                change_record(db, args.id, exclude=True)
            elif args.command == "image":
                export_image(db, args.id, args.path, timer=args.timer)
            elif args.command == "set-timer":
                set_timer_or_day(db, args.id, timer=args.timer)
            elif args.command == "set-day":
                set_timer_or_day(db, args.id, day=args.day)


if __name__ == "__main__":
    try:
        for stream in (sys.stdout, sys.stderr):
            if hasattr(stream, "reconfigure"):
                stream.reconfigure(errors="backslashreplace")
        if sys.platform == "win32":
            ctypes.windll.user32.SetProcessDPIAware()
        main()
    except (OSError, RuntimeError, ValueError, sqlite3.Error, json.JSONDecodeError, ImportError) as error:
        print(f"Error: {error}", file=sys.stderr)
        sys.exit(1)
