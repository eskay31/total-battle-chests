import contextlib
import csv
import io
import itertools
import json
import queue
import sqlite3
import sys
import tempfile
import threading
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

import chest_stats as app

NOW = "2026-12-06T14:00:00-05:00"
LATER = "2026-12-06T14:01:00-05:00"


class FakeImage:
    def save(self, output, format):
        output.write(b"image")


class Labeled(FakeImage):
    def __init__(self, label):
        self.label = label

    def save(self, output, format):
        output.write(self.label.encode())


class ChestStatsTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.settings_directory = tempfile.TemporaryDirectory()
        self.csv_path = Path(self.directory.name) / "summary.csv"
        self.xlsx_path = Path(self.directory.name) / "summary.xlsx"
        self.csv_patch = patch.object(app, "SUMMARY_CSV", self.csv_path)
        self.xlsx_patch = patch.object(app, "SUMMARY_XLSX", self.xlsx_path)
        self.settings_patch = patch.object(app, "SETTINGS", Path(self.settings_directory.name) / "settings.json")
        self.google_patch = patch.object(app, "GOOGLE_CONFIG", Path(self.settings_directory.name) / "config.json")
        self.sync_patch = patch.object(app, "SUMMARY_SYNC", app.SummarySync())
        self.csv_patch.start()
        self.xlsx_patch.start()
        self.settings_patch.start()
        self.google_patch.start()
        self.sync_patch.start()
        app.SETTINGS.write_text('{"google_enabled": false}', encoding="utf-8")
        app.GOOGLE_CONFIG.write_text(json.dumps({
            "google_sheet_url": "https://docs.google.com/spreadsheets/d/test-sheet/edit",
            "google_credentials_file": "test-key.json",
        }), encoding="utf-8")
        self.db = app.connect(":memory:")

    def tearDown(self):
        self.db.close()
        self.csv_patch.stop()
        self.xlsx_patch.stop()
        self.settings_patch.stop()
        self.google_patch.stop()
        self.sync_patch.stop()
        self.directory.cleanup()
        self.settings_directory.cleanup()

    def summary(self):
        with self.csv_path.open(encoding="utf-8-sig", newline="") as file:
            return list(csv.reader(file))

    def test_records_counts_and_review(self):
        image = FakeImage()
        for name in ("Alice", "Bob", "Alice"):
            app.record_click(self.db, NOW, image, None, lambda _: (name, 90, None))
        event_id, player, problem = app.record_click(
            self.db, NOW, image, None, lambda _: ("A1ice", 20, None)
        )
        self.assertIsNone(player)
        self.assertIn("confidence", problem)
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            app.report(self.db)
        self.assertIn("Alice\t2", output.getvalue())
        self.assertIn("players: 2; awaiting review: 1", output.getvalue())
        app.change_record(self.db, event_id, player="Alice")
        app.change_record(self.db, 2, exclude=True)
        rows = self.db.execute(
            "SELECT player, COUNT(*) FROM openings WHERE excluded = 0 GROUP BY player"
        ).fetchall()
        self.assertEqual(rows, [("Alice", 3)])

    def test_ocr_failure_remains_reviewable_with_image(self):
        def fail(_):
            raise RuntimeError("OCR unavailable")

        event_id, player, problem = app.record_click(self.db, NOW, FakeImage(), None, fail)
        self.assertIsNone(player)
        self.assertIn("OCR unavailable", problem)
        self.assertEqual(
            self.db.execute("SELECT screenshot, problem FROM openings WHERE id = ?", (event_id,)).fetchone(),
            (b"image", problem),
        )

    def test_stale_and_rapid_clicks_are_unresolved(self):
        events = queue.Queue()
        observer = app.Observer([10, 10, 20, 20], events)
        name_image, timer_image = FakeImage(), FakeImage()
        observer.update_frame(name_image, 100.0, timer_image)
        with patch.object(app.time, "monotonic", return_value=100.1):
            observer.click(15, 15, True, True)
            observer.click(15, 15, True, False)
            observer.click(25, 15, True, True)
        event = events.get_nowait()
        self.assertIsNone(event[3])
        self.assertIs(event[2], name_image)
        self.assertIs(event[4], timer_image)
        self.assertTrue(events.empty())
        observer.update_frame(FakeImage(), 100.2)
        with patch.object(app.time, "monotonic", return_value=100.3):
            observer.click(15, 15, True, True)
        self.assertIn("too soon", events.get_nowait()[3])
        with patch.object(app.time, "monotonic", return_value=102.0):
            observer.click(15, 15, True, True)
        self.assertIn("too old", events.get_nowait()[3])

    def test_click_uses_a_frame_captured_before_the_gifts_reaction(self):
        events = queue.Queue()
        observer = app.Observer([10, 10, 20, 20], events)
        before, during = FakeImage(), FakeImage()
        observer.update_frame(before, 100.0, before)
        observer.update_frame(during, 100.9, during)
        with patch.object(app.time, "monotonic", return_value=101.0):
            observer.click(15, 15, True, True)
        event = events.get_nowait()
        self.assertIs(event[2], before)
        self.assertIsNone(event[3])

    def test_bad_record_ids_and_blank_names_fail(self):
        with self.assertRaises(ValueError):
            app.change_record(self.db, 1, player=" ")
        with self.assertRaises(ValueError):
            app.change_record(self.db, 999, exclude=True)

    def test_calibration_rejects_overlapping_name_and_button(self):
        with self.assertRaisesRegex(ValueError, "overlap"):
            app.validate_config({"name": [10, 10, 200, 30], "button": [20, 15, 50, 25],
                                 "timer": [210, 80, 300, 100]})
        with self.assertRaisesRegex(ValueError, "timer"):
            app.validate_config({"name": [10, 10, 200, 30], "button": [210, 40, 300, 70]})
        with self.assertRaisesRegex(ValueError, "timer and name"):
            app.validate_config({"name": [10, 10, 200, 30], "button": [210, 40, 300, 70],
                                 "timer": [20, 15, 50, 25]})
        app.validate_config({"name": [10, 10, 200, 30], "button": [210, 40, 300, 70],
                             "timer": [210, 80, 300, 100]})

    def test_timer_ocr_requires_valid_confident_time(self):
        from PIL import Image
        image = Image.new("RGB", (80, 20), "white")
        for text, confidence, expected in (
            ("19:59:59", 90, 71999), ("0:00:00", 90, 0), ("20:00:00", 90, 72000),
            ("9h 37m", 90, 34620), ("9h37m", 90, 34620), ("19h 59m", 90, 71940),
            ("20:00:01", 90, None), ("19:60:00", 90, None),
            ("20h 1m", 90, None), ("9h 60m", 90, None), ("37m", 90, None),
            ("195959", 90, None), ("19:59:59", 20, None), ("", -1, None),
        ):
            result = {"text": [text], "conf": [confidence]}
            with self.subTest(text=text, confidence=confidence), patch("pytesseract.image_to_data", return_value=result):
                if expected is None:
                    with self.assertRaises(ValueError):
                        app.recognize_timer(image)
                else:
                    self.assertEqual(app.recognize_timer(image), expected)
        with patch("pytesseract.image_to_data", return_value={"text": ["9h", "37m"], "conf": [92, 95]}):
            self.assertEqual(app.recognize_timer(image), 34620)
        with patch("pytesseract.image_to_data", return_value={"text": ["9h", "37m"], "conf": [92, 20]}):
            with self.assertRaisesRegex(ValueError, "confidence"):
                app.recognize_timer(image)

    def test_auto_opens_each_chest_until_the_open_button_is_gone(self):
        def frame(label, button=True):
            return {"name": Labeled(label), "timer": Labeled(label), "button": button}
        frames = iter([frame("A"), frame("A"), frame("B"), frame("B"), frame("B"),
                       frame("B", False), frame("B", False)])
        click = unittest.mock.Mock()
        app.automate_loop(
            self.db, lambda: next(frames), lambda _: ("Alice", 90, None), lambda _: 16 * 3600,
            lambda visible: visible, lambda: None, click, threading.Event(),
            lambda _: True, lambda *_: self.fail("Unexpected prompt"), lambda event, _: event.is_set(),
        )
        self.assertEqual(click.call_count, 2)
        self.assertEqual(self.db.execute("SELECT player, problem FROM openings").fetchall(),
                         [("Alice", None), ("Alice", None)])
        self.assertEqual(self.summary(), [["Player", "Chests"], ["Alice", "2"]])

    def test_auto_stops_if_the_list_does_not_change_after_a_click(self):
        frame = {"name": Labeled("A"), "timer": Labeled("A"), "button": True}
        click = unittest.mock.Mock()
        errors = io.StringIO()
        with contextlib.redirect_stderr(errors), \
                patch.object(app.time, "monotonic", side_effect=itertools.count(0, 3)):
            app.automate_loop(
                self.db, lambda: frame, lambda _: ("Alice", 90, None), lambda _: 3600,
                lambda visible: visible, lambda: None, click, threading.Event(),
                lambda _: True, lambda *_: self.fail("Unexpected prompt"), lambda event, _: event.is_set(),
            )
        click.assert_called_once()
        self.assertIn("did not change", errors.getvalue())
        self.assertEqual(self.db.execute("SELECT player, problem FROM openings").fetchall(), [("Alice", None)])

    def test_auto_stops_without_clicking_if_the_gift_changes_before_the_click(self):
        frames = iter([{"name": Labeled("A"), "timer": Labeled("A"), "button": True},
                       {"name": Labeled("B"), "timer": Labeled("A"), "button": True}])
        click = unittest.mock.Mock()
        app.automate_loop(
            self.db, lambda: next(frames), lambda _: ("Alice", 90, None), lambda _: 3600,
            lambda visible: visible, lambda: None, click, threading.Event(),
            lambda _: True, lambda *_: self.fail("Unexpected prompt"), lambda event, _: event.is_set(),
        )
        click.assert_not_called()
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM openings").fetchone()[0], 0)

    def test_auto_prompts_for_failed_name_and_timer_then_resumes(self):
        def frame(label, button=True):
            return {"name": Labeled(label), "timer": Labeled(label), "button": button}
        frames = iter([frame("A"), frame("A"), frame("A", False), frame("A", False)])
        answers = iter(["Alice", "invalid", "9h 37m"])
        prompts = []
        def ask(text, _):
            prompts.append(text)
            return next(answers)
        def bad_timer(_):
            raise ValueError("unreadable timer")
        click = unittest.mock.Mock()
        with contextlib.redirect_stderr(io.StringIO()):
            app.automate_loop(
                self.db, lambda: next(frames), lambda _: ("A1ice", 10, None), bad_timer,
                lambda visible: visible, lambda: None, click, threading.Event(),
                lambda _: True, ask, lambda event, _: event.is_set(),
            )
        self.assertEqual(click.call_count, 1)
        self.assertEqual(len(prompts), 3)
        self.assertIn("player name", prompts[0])
        self.assertIn("timer", prompts[1])
        self.assertEqual(self.db.execute("SELECT player, timer_seconds FROM openings").fetchone(), ("Alice", 34620))

    def test_auto_emergency_stop_before_click(self):
        frame = {"name": Labeled("A"), "timer": Labeled("A"), "button": True}
        stop = threading.Event()
        def ready(_):
            stop.set()
            return True
        click = unittest.mock.Mock()
        app.automate_loop(
            self.db, lambda: frame, lambda _: ("Alice", 90, None), lambda _: 3600,
            lambda visible: visible, lambda: None, click, stop,
            ready, lambda *_: self.fail("Unexpected prompt"), lambda event, _: event.is_set(),
        )
        click.assert_not_called()
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM openings").fetchone()[0], 0)

    def test_auto_click_error_leaves_reviewable_record(self):
        frame = {"name": Labeled("A"), "timer": Labeled("A"), "button": True}
        def fail():
            raise OSError("mouse unavailable")
        with self.assertRaisesRegex(RuntimeError, r"record #1 remains in review"):
            app.automate_loop(
                self.db, lambda: frame, lambda _: ("Alice", 90, None), lambda _: 3600,
                lambda visible: visible, lambda: None, fail, threading.Event(),
                lambda _: True, lambda *_: self.fail("Unexpected prompt"), lambda event, _: event.is_set(),
            )
        self.assertEqual(self.db.execute("SELECT problem FROM openings").fetchone(),
                         ("Automatic click not completed",))
        self.assertEqual(self.summary(), [["Player", "Chests"]])

    def test_auto_requires_reliable_open_button(self):
        from PIL import Image
        image = Image.new("RGB", (100, 30))
        with patch.object(app, "bright_text_ocr", return_value=[("Open", 95)]):
            self.assertTrue(app.is_open_button(image))
        with patch.object(app, "bright_text_ocr", return_value=[("Open", 20)]):
            self.assertFalse(app.is_open_button(image))

    @unittest.skipUnless(sys.platform == "win32", "Windows console input")
    def test_auto_prompt_accepts_unicode_and_stops_without_enter(self):
        keys = iter(["Л", "і", "н", "е", "л", "\r"])
        with contextlib.redirect_stdout(io.StringIO()), patch("msvcrt.kbhit", return_value=True), \
                patch("msvcrt.getwch", side_effect=lambda: next(keys)):
            self.assertEqual(app.prompt_with_stop("Name: ", threading.Event()), "Лінел")
        stop = threading.Event()
        def emergency():
            stop.set()
            return False
        with contextlib.redirect_stdout(io.StringIO()), patch("msvcrt.kbhit", side_effect=emergency):
            self.assertEqual(app.prompt_with_stop("Name: ", stop), "")

    @unittest.skipUnless(sys.platform == "win32", "Windows mutex")
    def test_tracker_lock_rejects_a_second_instance(self):
        with patch.object(app, "DATABASE", Path(self.directory.name) / "lock-test.sqlite3"):
            with app.tracker_lock():
                with self.assertRaisesRegex(RuntimeError, "Another watcher"):
                    with app.tracker_lock():
                        self.fail("Second tracker should not start")
            with app.tracker_lock():
                pass

    def test_timer_subtracts_elapsed_time_and_survives_correction(self):
        from openpyxl import load_workbook
        clicked_at = datetime(2026, 12, 6, 13, 0).astimezone().isoformat()
        event_id, _, _ = app.record_click(
            self.db, clicked_at, FakeImage(), None, lambda _: ("Alice", 90, None),
            timer_image=FakeImage(), timer_ocr=lambda _: 18 * 3600,
        )
        report_at, seconds = self.db.execute(
            "SELECT report_at, timer_seconds FROM openings WHERE id = ?", (event_id,)
        ).fetchone()
        self.assertEqual(datetime.fromisoformat(report_at).replace(tzinfo=None), datetime(2026, 12, 6, 11))
        self.assertEqual(seconds, 18 * 3600)
        app.change_record(self.db, event_id, player="Bob")
        workbook = load_workbook(self.xlsx_path)
        self.assertEqual(workbook.sheetnames, ["2026-12-05"])
        self.assertEqual(list(workbook.active.values), [("Player", "Chests"), ("Bob", 1)])
        workbook.close()

    def test_timer_adjustment_obeys_exact_noon_boundary(self):
        from openpyxl import load_workbook
        clicked_at = datetime(2026, 12, 6, 13, 0).astimezone().isoformat()
        for seconds, player in ((19 * 3600, "At noon"), (19 * 3600 - 1, "Before noon")):
            app.record_click(
                self.db, clicked_at, FakeImage(), None, lambda _, player=player: (player, 90, None),
                timer_image=FakeImage(), timer_ocr=lambda _, seconds=seconds: seconds,
            )
        workbook = load_workbook(self.xlsx_path)
        self.assertEqual(list(workbook["2026-12-05"].values), [("Player", "Chests"), ("Before noon", 1)])
        self.assertEqual(list(workbook["2026-12-06"].values), [("Player", "Chests"), ("At noon", 1)])
        workbook.close()

    def test_sixteen_hour_timer_at_five_pm_is_after_noon(self):
        from openpyxl import load_workbook
        clicked_at = datetime(2026, 12, 7, 17, 0).astimezone().isoformat()
        event_id, _, _ = app.record_click(
            self.db, clicked_at, FakeImage(), None, lambda _: ("Alice", 90, None),
            timer_image=FakeImage(), timer_ocr=lambda _: 16 * 3600,
        )
        report_at = self.db.execute("SELECT report_at FROM openings WHERE id = ?", (event_id,)).fetchone()[0]
        self.assertEqual(datetime.fromisoformat(report_at).replace(tzinfo=None), datetime(2026, 12, 7, 13))
        workbook = load_workbook(self.xlsx_path)
        self.assertEqual(list(workbook["2026-12-07"].values), [("Player", "Chests"), ("Alice", 1)])
        workbook.close()

    def test_unreadable_timer_goes_to_review_until_corrected(self):
        from openpyxl import load_workbook
        clicked_at = datetime(2026, 12, 6, 13, 0).astimezone().isoformat()
        def unreadable(_):
            raise ValueError("Invalid timer reading")
        errors = io.StringIO()
        with contextlib.redirect_stderr(errors):
            event_id, player, _ = app.record_click(
                self.db, clicked_at, FakeImage(), None, lambda _: ("Alice", 90, None),
                timer_image=FakeImage(), timer_ocr=unreadable,
            )
        self.assertEqual(player, "Alice")
        self.assertIn("Timer needs review", errors.getvalue())
        self.assertEqual(
            self.db.execute("SELECT report_at, timer_seconds, timer_problem, timer_screenshot FROM openings WHERE id = ?",
                            (event_id,)).fetchone(),
            (None, None, "Invalid timer reading", b"image"),
        )
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            app.report(self.db)
            app.review(self.db)
            app.history(self.db)
        self.assertIn("Recorded: 0; players: 0; awaiting review: 1", output.getvalue())
        self.assertIn("player: Alice", output.getvalue())
        self.assertIn("timer unavailable: Invalid timer reading", output.getvalue())
        self.assertEqual(self.summary(), [["Player", "Chests"]])
        workbook = load_workbook(self.xlsx_path)
        self.assertEqual(workbook.sheetnames, ["No records"])
        workbook.close()
        image_path = Path(self.directory.name) / "timer.png"
        app.export_image(self.db, event_id, image_path, timer=True)
        self.assertEqual(image_path.read_bytes(), b"image")
        with self.assertRaises(FileExistsError):
            app.export_image(self.db, event_id, image_path, timer=True)
        app.change_record(self.db, event_id, player="Bob")
        self.assertEqual(self.summary(), [["Player", "Chests"]])
        with self.assertRaises(ValueError):
            app.set_timer_or_day(self.db, event_id, timer="not a timer")
        app.set_timer_or_day(self.db, event_id, timer="18h 0m")
        self.assertEqual(self.summary(), [["Player", "Chests"], ["Bob", "1"]])
        workbook = load_workbook(self.xlsx_path)
        self.assertEqual(list(workbook["2026-12-05"].values), [("Player", "Chests"), ("Bob", 1)])
        workbook.close()
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            app.review(self.db)
        self.assertIn("No clicks need review", output.getvalue())

    def test_existing_timer_failure_can_be_resolved_by_period_day(self):
        from openpyxl import load_workbook
        self.db.execute(
            "INSERT INTO openings (clicked_at, player, timer_problem) VALUES (?, ?, ?)",
            (NOW, "Alice", "Old timer failure"),
        )
        self.db.commit()
        app.save_summary(self.db)
        self.assertEqual(self.summary(), [["Player", "Chests"]])
        with self.assertRaisesRegex(ValueError, "No timer image"):
            app.export_image(self.db, 1, Path(self.directory.name) / "timer.png", timer=True)
        with self.assertRaises(ValueError):
            app.set_timer_or_day(self.db, 1, day="2026-02-30")
        app.set_timer_or_day(self.db, 1, day="2026-12-05")
        self.assertEqual(self.summary(), [["Player", "Chests"], ["Alice", "1"]])
        workbook = load_workbook(self.xlsx_path)
        self.assertEqual(list(workbook["2026-12-05"].values), [("Player", "Chests"), ("Alice", 1)])
        workbook.close()

    def test_name_and_timer_problems_are_resolved_independently(self):
        def unreadable(_):
            raise ValueError("Timer unreadable")
        with contextlib.redirect_stderr(io.StringIO()):
            event_id, _, _ = app.record_click(
                self.db, NOW, FakeImage(), None, lambda _: ("A1ice", 10, None),
                timer_image=FakeImage(), timer_ocr=unreadable,
            )
        app.set_timer_or_day(self.db, event_id, timer="1h 0m")
        self.assertEqual(self.summary(), [["Player", "Chests"]])
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            app.review(self.db)
        self.assertIn("OCR confidence was too low", output.getvalue())
        app.change_record(self.db, event_id, player="Alice")
        self.assertEqual(self.summary(), [["Player", "Chests"], ["Alice", "1"]])

    def test_stale_frame_timer_is_not_used(self):
        timer_ocr = unittest.mock.Mock(return_value=3600)
        with contextlib.redirect_stderr(io.StringIO()):
            event_id, player, _ = app.record_click(
                self.db, NOW, FakeImage(), "Screen image was too old at the time of the click",
                timer_image=FakeImage(), timer_ocr=timer_ocr,
            )
        timer_ocr.assert_not_called()
        self.assertIsNone(player)
        self.assertEqual(
            self.db.execute("SELECT report_at, timer_problem FROM openings WHERE id = ?", (event_id,)).fetchone(),
            (None, "The captured frame may not match the clicked gift"),
        )

    def test_existing_database_migrates_without_changing_old_records(self):
        path = Path(self.directory.name) / "old.sqlite3"
        with sqlite3.connect(path) as old:
            old.execute("""CREATE TABLE openings (
                id INTEGER PRIMARY KEY, clicked_at TEXT NOT NULL, player TEXT, suggestion TEXT,
                confidence REAL, problem TEXT, screenshot BLOB, excluded INTEGER NOT NULL DEFAULT 0
            )""")
            old.execute("INSERT INTO openings (clicked_at, player) VALUES (?, ?)", (NOW, "Alice"))
        with contextlib.closing(app.connect(path)) as migrated:
            app.save_daily_workbook(migrated)
            self.assertEqual(migrated.execute(
                "SELECT clicked_at, player, report_at FROM openings"
            ).fetchone(), (NOW, "Alice", None))
        from openpyxl import load_workbook
        workbook = load_workbook(self.xlsx_path)
        self.assertEqual(workbook.sheetnames, ["2026-12-06"])
        workbook.close()

    def test_migration_recalculates_saved_timers_once_and_preserves_manual_dates(self):
        path = Path(self.directory.name) / "old-timers.sqlite3"
        clicked_at = datetime(2026, 12, 7, 17, 0).astimezone().isoformat()
        with sqlite3.connect(path) as old:
            old.execute("""CREATE TABLE openings (
                id INTEGER PRIMARY KEY, clicked_at TEXT NOT NULL, player TEXT, suggestion TEXT,
                confidence REAL, problem TEXT, screenshot BLOB, excluded INTEGER NOT NULL DEFAULT 0,
                report_at TEXT, timer_seconds INTEGER, timer_problem TEXT, timer_screenshot BLOB
            )""")
            old.executemany(
                "INSERT INTO openings (clicked_at, player, report_at, timer_seconds) VALUES (?, ?, ?, ?)",
                [(clicked_at, "Alice", "2026-12-07T01:00:00-05:00", 16 * 3600),
                 (clicked_at, "Bob", "2026-12-05T12:00:00-05:00", None)],
            )
        with contextlib.closing(app.connect(path)) as migrated:
            rows = migrated.execute("SELECT player, report_at FROM openings ORDER BY id").fetchall()
            self.assertEqual(datetime.fromisoformat(rows[0][1]).replace(tzinfo=None), datetime(2026, 12, 7, 13))
            self.assertEqual(rows[1], ("Bob", "2026-12-05T12:00:00-05:00"))
            self.assertEqual(migrated.execute("PRAGMA user_version").fetchone()[0], 1)
            migrated.execute("UPDATE openings SET report_at = ? WHERE player = 'Alice'", ("unchanged",))
            migrated.commit()
        with contextlib.closing(app.connect(path)) as migrated:
            self.assertEqual(migrated.execute("SELECT report_at FROM openings WHERE player = 'Alice'").fetchone()[0],
                             "unchanged")

    def test_csv_tracks_records_corrections_and_discards(self):
        image = FakeImage()
        app.record_click(self.db, NOW, image, None, lambda _: ("Alice, Jr.", 90, None))
        app.record_click(self.db, NOW, image, None, lambda _: ("Bob", 90, None))
        event_id, _, _ = app.record_click(self.db, NOW, image, None, lambda _: ("Alice", 5, None))
        self.assertEqual(self.summary(), [["Player", "Chests"], ["Alice, Jr.", "1"], ["Bob", "1"]])
        app.change_record(self.db, event_id, player="Alice, Jr.")
        self.assertEqual(self.summary(), [["Player", "Chests"], ["Alice, Jr.", "2"], ["Bob", "1"]])
        app.change_record(self.db, 2, exclude=True)
        self.assertEqual(self.summary(), [["Player", "Chests"], ["Alice, Jr.", "2"]])
        app.change_record(self.db, 2, player="Bob")
        self.assertEqual(self.summary(), [["Player", "Chests"], ["Alice, Jr.", "2"], ["Bob", "1"]])

    def test_report_rebuilds_csv_and_write_error_preserves_record(self):
        errors = io.StringIO()
        with contextlib.redirect_stderr(errors), patch.object(app.os, "replace", side_effect=OSError("file locked")):
            app.record_click(self.db, NOW, FakeImage(), None, lambda _: ("Alice", 90, None))
        self.assertEqual(self.db.execute("SELECT player FROM openings").fetchall(), [("Alice",)])
        self.assertEqual(list(Path(self.directory.name).iterdir()), [])
        self.assertIn("Could not update CSV", errors.getvalue())
        self.assertIn("Could not update Excel", errors.getvalue())
        self.assertEqual(app.SUMMARY_SYNC.failed, {"CSV", "Excel"})
        with contextlib.redirect_stdout(io.StringIO()):
            app.report(self.db)
        self.assertFalse(app.SUMMARY_SYNC.failed)
        self.assertEqual(self.summary(), [["Player", "Chests"], ["Alice", "1"]])

    def test_workbook_groups_noon_boundaries_and_tracks_corrections(self):
        from openpyxl import load_workbook

        self.db.executemany(
            "INSERT INTO openings (clicked_at, player, excluded) VALUES (?, ?, ?)",
            [
                ("2026-03-07T11:59:59-05:00", "Alice", 0),
                ("2026-03-07T12:00:00-05:00", "Alice", 0),
                ("2026-03-08T11:59:59-04:00", "Alice", 0),
                ("2026-03-08T12:00:00-04:00", "=Bob", 0),
                ("2026-03-08T14:00:00-04:00", "Excluded", 1),
                ("2026-03-08T14:00:00-04:00", None, 0),
            ],
        )
        self.db.commit()
        app.save_summary(self.db)
        workbook = load_workbook(self.xlsx_path)
        self.assertEqual(workbook.sheetnames, ["2026-03-06", "2026-03-07", "2026-03-08"])
        self.assertEqual(list(workbook["2026-03-06"].values), [("Player", "Chests"), ("Alice", 1)])
        self.assertEqual(list(workbook["2026-03-07"].values), [("Player", "Chests"), ("Alice", 2)])
        self.assertEqual(list(workbook["2026-03-08"].values), [("Player", "Chests"), ("=Bob", 1)])
        self.assertEqual(workbook["2026-03-08"]["A2"].data_type, "s")
        workbook.close()
        app.change_record(self.db, 2, exclude=True)
        app.change_record(self.db, 6, player="Alice")
        workbook = load_workbook(self.xlsx_path)
        self.assertEqual(list(workbook["2026-03-07"].values), [("Player", "Chests"), ("Alice", 1)])
        self.assertEqual(list(workbook["2026-03-08"].values), [("Player", "Chests"), ("=Bob", 1), ("Alice", 1)])
        workbook.close()

    def write_members(self, names, header=None):
        from openpyxl import Workbook
        workbook = Workbook()
        sheet = workbook.active
        sheet.title = "Members"
        for name in ([header] if header else []) + list(names):
            sheet.append([name])
        workbook.save(self.xlsx_path)
        workbook.close()

    def test_google_sync_updates_only_date_tabs_with_roster_and_counts(self):
        api = unittest.mock.Mock()
        api.values.return_value.get.return_value.execute.return_value = {
            "values": [["Members"], ["Alice"], ["Bob"]]
        }
        api.get.return_value.execute.return_value = {"sheets": [
            {"properties": {"title": "Members", "sheetId": 1}},
            {"properties": {"title": "2026-03-07", "sheetId": 2}},
            {"properties": {"title": "Other", "sheetId": 3}},
        ]}
        self.db.executemany("INSERT INTO openings (clicked_at, player) VALUES (?, ?)", [
            ("2026-03-07T13:00:00-05:00", "alice"),
            ("2026-03-08T13:00:00-04:00", "=Visitor"),
        ])
        self.db.commit()
        with patch("google.oauth2.service_account.Credentials.from_service_account_file") as credentials, \
             patch("google_auth_httplib2.AuthorizedHttp"), \
             patch("googleapiclient.discovery.build") as build:
            build.return_value.spreadsheets.return_value = api
            app.save_google_summary(self.db)
        self.assertEqual(credentials.call_args.args[0], str(app.ROOT / "test-key.json"))
        self.assertEqual(api.values.return_value.get.call_args.kwargs["spreadsheetId"], "test-sheet")
        requests = api.batchUpdate.call_args.kwargs["body"]["requests"]
        self.assertEqual(len(requests), 3)
        self.assertEqual(requests[0]["updateCells"]["range"]["sheetId"], 2)
        rows = requests[0]["updateCells"]["rows"]
        self.assertEqual(rows[1]["values"][0]["userEnteredValue"], {"stringValue": "Alice"})
        self.assertEqual(rows[2]["values"][1]["userEnteredValue"], {"numberValue": 0})
        self.assertEqual(requests[1]["addSheet"]["properties"]["title"], "2026-03-08")
        self.assertEqual(requests[2]["updateCells"]["rows"][1]["values"][0]["userEnteredValue"],
                         {"stringValue": "=Visitor"})

    def test_google_sync_does_not_write_if_roster_is_empty(self):
        api = unittest.mock.Mock()
        api.values.return_value.get.return_value.execute.return_value = {"values": []}
        with patch("google.oauth2.service_account.Credentials.from_service_account_file"), \
             patch("google_auth_httplib2.AuthorizedHttp"), \
             patch("googleapiclient.discovery.build") as build:
            build.return_value.spreadsheets.return_value = api
            with self.assertRaisesRegex(OSError, "no names"):
                app.save_google_summary(self.db)
        api.batchUpdate.assert_not_called()

    def test_google_config_accepts_url_and_relative_credentials(self):
        app.GOOGLE_CONFIG.write_text(json.dumps({
            "google_sheet_url": "https://docs.google.com/spreadsheets/d/new_id-42/edit?gid=1#gid=1",
            "google_credentials_file": "new-key.json",
        }), encoding="utf-8")
        self.assertEqual(app.load_google_config(), ("new_id-42", app.ROOT / "new-key.json"))
        for url in ("https://drive.google.com/file/d/new_id-42/view?usp=sharing",
                    "https://drive.google.com/open?id=new_id-42"):
            app.GOOGLE_CONFIG.write_text(json.dumps({
                "google_sheet_url": url, "google_credentials_file": "new-key.json"
            }), encoding="utf-8")
            self.assertEqual(app.load_google_config(), ("new_id-42", app.ROOT / "new-key.json"))
        app.set_google_enabled(True)
        app.MEMBERS_CACHE.update(key="test-sheet", names=["Old roster"])
        self.assertEqual(app.load_members(), [])

    def test_invalid_google_config_warns_without_blocking_local_records(self):
        app.GOOGLE_CONFIG.write_text(json.dumps({
            "google_sheet_url": "https://example.com/spreadsheets/d/wrong/edit",
            "google_credentials_file": "key.json",
        }), encoding="utf-8")
        self.db.execute("INSERT INTO openings (clicked_at, player) VALUES (?, ?)", (NOW, "Alice"))
        self.db.commit()
        app.set_google_enabled(True)
        errors = io.StringIO()
        with contextlib.redirect_stderr(errors):
            app.save_summary(self.db)
        self.assertIn("Invalid Google Sheets or Drive URL", errors.getvalue())
        self.assertEqual(app.SUMMARY_SYNC.failed, {"Google Sheets"})
        self.assertEqual(self.summary(), [["Player", "Chests"], ["Alice", "1"]])
        app.set_google_enabled(False)
        app.GOOGLE_CONFIG.unlink()
        with patch.object(app, "save_google_summary") as google:
            app.save_summary(self.db)
            google.assert_not_called()
        self.assertTrue(self.xlsx_path.exists())

    def test_google_failure_keeps_records_and_retries(self):
        self.db.execute("INSERT INTO openings (clicked_at, player) VALUES (?, ?)", (NOW, "Alice"))
        self.db.commit()
        errors = io.StringIO()
        app.set_google_enabled(True)
        with patch.object(app, "save_google_summary", side_effect=[OSError("offline"), None]) as sync, \
             contextlib.redirect_stderr(errors), contextlib.redirect_stdout(io.StringIO()):
            app.save_summary(self.db)
            self.assertEqual(app.SUMMARY_SYNC.failed, {"Google Sheets"})
            self.assertEqual(self.summary(), [["Player", "Chests"], ["Alice", "1"]])
            self.assertEqual(self.db.execute("SELECT player FROM openings").fetchone(), ("Alice",))
            app.SUMMARY_SYNC.sync(self.db, failed_only=True)
            self.assertFalse(app.SUMMARY_SYNC.failed)
            self.assertEqual(sync.call_count, 2)
        self.assertIn("offline", errors.getvalue())

    def test_google_is_disabled_by_default_but_saved_choice_is_preserved(self):
        app.SETTINGS.unlink()
        app.GOOGLE_CONFIG.unlink()
        with patch.object(app, "save_google_summary") as google:
            self.assertFalse(app.google_enabled())
            app.save_summary(self.db)
            google.assert_not_called()
        self.assertTrue(self.xlsx_path.exists())
        app.set_google_enabled(True)
        self.assertTrue(app.google_enabled())

    def test_google_switch_persists_and_uses_only_selected_roster_and_report(self):
        self.write_members(["Local member"])
        self.db.execute("INSERT INTO openings (clicked_at, player) VALUES (?, ?)", (NOW, "Local member"))
        self.db.commit()
        with patch.object(app, "save_google_summary") as google:
            app.MEMBERS_CACHE.update(key="test-sheet", names=["Google member"])
            app.SUMMARY_SYNC.failed.add("Google Sheets")
            app.set_google_enabled(False)
            self.assertFalse(app.google_enabled())
            self.assertEqual(app.load_members(), ["Local member"])
            app.save_summary(self.db)
            google.assert_not_called()
            self.assertNotIn("Google Sheets", app.SUMMARY_SYNC.failed)
            from openpyxl import load_workbook
            workbook = load_workbook(self.xlsx_path, read_only=True)
            try:
                self.assertEqual(list(workbook["2026-12-06"].values),
                                 [("Player", "Chests"), ("Local member", 1)])
            finally:
                workbook.close()
            app.set_google_enabled(True)
            self.assertTrue(app.google_enabled())
            self.assertEqual(app.load_members(), [])
            app.save_summary(self.db)
            google.assert_called_once_with(self.db)

    def test_invalid_google_setting_does_not_enable_sync(self):
        app.SETTINGS.write_text('{"google_enabled": "false"}', encoding="utf-8")
        with patch.object(app, "save_google_summary") as google:
            with self.assertRaisesRegex(ValueError, "Invalid Google setting"):
                app.save_summary(self.db)
            google.assert_not_called()

    def test_switch_waits_for_in_progress_sync(self):
        done = threading.Event()
        with app.SUMMARY_SYNC.lock:
            thread = threading.Thread(target=lambda: (app.set_google_enabled(False), done.set()))
            thread.start()
            self.assertFalse(done.wait(0.1))
        thread.join(timeout=2)
        self.assertTrue(done.is_set())
        self.assertFalse(app.google_enabled())

    def test_workbook_keeps_members_and_lists_zero_score_members_each_day(self):
        from openpyxl import load_workbook

        self.write_members(["Alice", "Bob", "Carol"])
        self.db.executemany(
            "INSERT INTO openings (clicked_at, player) VALUES (?, ?)",
            [("2026-03-07T13:00:00-05:00", "alice"), ("2026-03-08T13:00:00-04:00", "Bob"),
             ("2026-03-08T13:01:00-04:00", "Visitor")],
        )
        self.db.commit()
        app.save_summary(self.db)
        app.save_summary(self.db)
        workbook = load_workbook(self.xlsx_path)
        self.assertEqual(workbook.sheetnames, ["Members", "2026-03-07", "2026-03-08"])
        self.assertEqual([row[0] for row in workbook["Members"].values], ["Alice", "Bob", "Carol"])
        self.assertEqual(list(workbook["2026-03-07"].values),
                         [("Player", "Chests"), ("Alice", 1), ("Bob", 0), ("Carol", 0)])
        self.assertEqual(list(workbook["2026-03-08"].values),
                         [("Player", "Chests"), ("Bob", 1), ("Visitor", 1), ("Alice", 0), ("Carol", 0)])
        workbook.close()

    def test_unreadable_existing_workbook_is_not_overwritten(self):
        self.xlsx_path.write_bytes(b"not a workbook")
        with contextlib.redirect_stderr(io.StringIO()):
            app.save_summary(self.db)
        self.assertEqual(self.xlsx_path.read_bytes(), b"not a workbook")
        self.assertEqual(app.SUMMARY_SYNC.failed, {"Excel"})

    def test_names_are_matched_to_members_without_guessing(self):
        self.write_members(["Alice", "luiz", "Daledeyl", "Dairamar"], header="Members")
        app.MEMBERS_CACHE.update(key=None, names=[])
        image = FakeImage()
        cases = [
            (("LUIZ", 50, "OCR confidence was too low"), "luiz", "luiz"),
            (("A1ice", 90, None), "Alice", "Alice"),
            (("A1ice", 50, "OCR confidence was too low"), None, "Alice"),
            (("LUIZ", 20, "OCR confidence was too low"), None, "luiz"),
            (("Stranger", 90, None), "Stranger", "Stranger"),
            (("Dale", 90, None), "Dale", "Dale"),
        ]
        for ocr_result, player, suggestion in cases:
            with self.subTest(ocr=ocr_result):
                result = app.read_name(self.db, image, lambda _: ocr_result)
                self.assertEqual((result[0], result[1]), (player, suggestion))

    def test_workbook_empty_and_failed_update_can_be_rebuilt(self):
        from openpyxl import load_workbook

        app.save_summary(self.db)
        workbook = load_workbook(self.xlsx_path)
        self.assertEqual(workbook.sheetnames, ["No records"])
        workbook.close()
        real_replace = app.os.replace

        def replace(source, target):
            if target == self.xlsx_path:
                raise PermissionError("workbook locked")
            return real_replace(source, target)

        errors = io.StringIO()
        with contextlib.redirect_stderr(errors), patch.object(app.os, "replace", side_effect=replace):
            app.record_click(self.db, NOW, FakeImage(), None, lambda _: ("Alice", 90, None))
        self.assertIn("workbook locked", errors.getvalue())
        self.assertEqual(app.SUMMARY_SYNC.failed, {"Excel"})
        self.assertEqual(self.db.execute("SELECT player FROM openings").fetchall(), [("Alice",)])
        self.assertEqual(sorted(path.name for path in Path(self.directory.name).iterdir()), ["summary.csv", "summary.xlsx"])
        with contextlib.redirect_stdout(io.StringIO()):
            app.report(self.db)
        workbook = load_workbook(self.xlsx_path)
        self.assertEqual(list(workbook["2026-12-06"].values), [("Player", "Chests"), ("Alice", 1)])
        workbook.close()

    def test_watcher_continues_recording_and_retries_workbook_when_idle(self):
        from openpyxl import load_workbook

        real_replace = app.os.replace
        locked = True
        calls = 0

        def replace(source, target):
            if target == self.xlsx_path and locked:
                raise PermissionError("access denied")
            return real_replace(source, target)

        def next_event(timeout):
            nonlocal locked, calls
            calls += 1
            if calls <= 2:
                return ("click", NOW, FakeImage(), None, None)
            if calls == 3:
                locked = False
                raise queue.Empty
            raise KeyboardInterrupt

        events = unittest.mock.Mock()
        events.get.side_effect = next_event
        errors = io.StringIO()
        output = io.StringIO()
        with contextlib.redirect_stderr(errors), contextlib.redirect_stdout(output):
            with patch.object(app.os, "replace", side_effect=replace):
                with self.assertRaises(KeyboardInterrupt):
                    app.process_events(self.db, events, lambda _: ("Alice", 90, None))
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM openings WHERE player='Alice'").fetchone()[0], 2)
        self.assertEqual(errors.getvalue().count("Could not update Excel"), 1)
        self.assertIn("Excel summary updated", output.getvalue())
        self.assertFalse(app.SUMMARY_SYNC.failed)
        workbook = load_workbook(self.xlsx_path)
        self.assertEqual(list(workbook["2026-12-06"].values), [("Player", "Chests"), ("Alice", 2)])
        workbook.close()

    @unittest.skipUnless(sys.platform == "win32", "Windows file sharing semantics")
    def test_real_windows_excel_lock_preserves_records_and_recovers(self):
        import ctypes
        from ctypes import wintypes
        from openpyxl import load_workbook

        app.save_summary(self.db)
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.CreateFileW.argtypes = [
            wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
            wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
        ]
        kernel.CreateFileW.restype = wintypes.HANDLE
        kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel.CloseHandle.restype = wintypes.BOOL
        handle = kernel.CreateFileW(str(self.xlsx_path), 0x80000000, 1, None, 3, 0x80, None)
        if handle == ctypes.c_void_p(-1).value:
            raise ctypes.WinError(ctypes.get_last_error())
        errors = io.StringIO()
        try:
            with contextlib.redirect_stderr(errors):
                app.record_click(self.db, NOW, FakeImage(), None, lambda _: ("Alice", 90, None))
                app.record_click(self.db, LATER, FakeImage(), None, lambda _: ("Bob", 90, None))
            self.assertEqual(app.SUMMARY_SYNC.failed, {"Excel"})
            self.assertEqual(self.db.execute("SELECT COUNT(*) FROM openings").fetchone()[0], 2)
            self.assertIn("Could not update Excel", errors.getvalue())
        finally:
            if not kernel.CloseHandle(handle):
                raise ctypes.WinError(ctypes.get_last_error())
        with contextlib.redirect_stdout(io.StringIO()):
            app.SUMMARY_SYNC.sync(self.db, failed_only=True)
        self.assertFalse(app.SUMMARY_SYNC.failed)
        workbook = load_workbook(self.xlsx_path)
        self.assertEqual(
            list(workbook["2026-12-06"].values),
            [("Player", "Chests"), ("Alice", 1), ("Bob", 1)],
        )
        workbook.close()

    def test_multilingual_disagreement_remains_reviewable_even_at_high_confidence(self):
        from PIL import Image
        image = Image.new("RGB", (20, 10), "white")
        results = [
            {"text": ["Ліпе!"], "conf": [89]},
            {"text": ["Nlinel"], "conf": [44]},
        ]
        with patch("pytesseract.image_to_data", side_effect=results) as read:
            event_id, player, problem = app.record_click(
                self.db, NOW, image, None,
                lambda img: app.recognize(img, "eng+script/Cyrillic"),
            )
        self.assertIsNone(player)
        self.assertIn("disagree", problem)
        self.assertEqual(read.call_args_list[0].kwargs["lang"], "eng+script/Cyrillic")
        self.assertEqual(read.call_args_list[1].kwargs["lang"], "eng")
        self.assertEqual(
            self.db.execute("SELECT suggestion, confidence FROM openings WHERE id = ?", (event_id,)).fetchone(),
            ("Ліпе!", 89),
        )
        self.assertEqual(self.summary(), [["Player", "Chests"]])

    def test_ocr_receives_space_around_cropped_name(self):
        from PIL import Image
        image = Image.new("RGB", (20, 10), "black")
        with patch("pytesseract.image_to_data", return_value={"text": ["Alice"], "conf": [90]}) as ocr:
            self.assertEqual(app.recognize(image), ("Alice", 90, None))
        processed = ocr.call_args.args[0]
        self.assertEqual(processed.getpixel((0, 0)), 255)
        self.assertEqual(processed.getpixel((processed.width // 2, processed.height // 2)), 0)

    def test_installed_languages_includes_windows_script_paths(self):
        import subprocess
        result = subprocess.CompletedProcess(
            args=[], returncode=0,
            stdout="List of available languages (2):\neng\nscript\\Cyrillic\n", stderr=""
        )
        with patch.object(app.subprocess, "run", return_value=result):
            self.assertEqual(app.installed_languages("tesseract"), {"eng", "script/Cyrillic"})

    def test_remembered_image_counts_future_matches_without_ocr(self):
        image = FakeImage()
        event_id, _, _ = app.record_click(
            self.db, NOW, image, None, lambda _: ("uncertain", 10, None)
        )
        app.change_record(self.db, event_id, player="Player 13", remember=True)
        ocr = unittest.mock.Mock(side_effect=AssertionError("OCR should not run"))
        _, player, problem = app.record_click(self.db, LATER, image, None, ocr)
        self.assertEqual((player, problem), ("Player 13", None))
        ocr.assert_not_called()
        self.assertEqual(self.summary(), [["Player", "Chests"], ["Player 13", "2"]])
        _, player, problem = app.record_click(
            self.db, LATER, image, "Clicked too soon after the previous opening", ocr
        )
        self.assertIsNone(player)
        self.assertIn("too soon", problem)
        with self.assertRaisesRegex(ValueError, "may not match"):
            app.change_record(self.db, 3, player="Wrong", remember=True)

    def test_remember_requires_image_and_unmatched_images_use_ocr(self):
        event_id, _, _ = app.record_click(self.db, NOW, None, "No screen image was available before the click")
        with self.assertRaisesRegex(ValueError, "No screen image"):
            app.change_record(self.db, event_id, player="Player", remember=True)
        first_id, _, _ = app.record_click(self.db, NOW, FakeImage(), None, lambda _: ("Alice", 90, None))
        app.change_record(self.db, first_id, player="Alias", remember=True)

        class OtherImage:
            def save(self, output, format):
                output.write(b"different image")

        _, player, _ = app.record_click(self.db, LATER, OtherImage(), None, lambda _: ("Bob", 90, None))
        self.assertEqual(player, "Bob")


if __name__ == "__main__":
    unittest.main()
