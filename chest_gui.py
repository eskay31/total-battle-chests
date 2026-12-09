"""Tray GUI for the Total Battle chest tracker (automatic opening or watching)."""

import ctypes
import os
import queue
import re
import sqlite3
import sys
import threading
import tkinter as tk
from pathlib import Path
from tkinter import messagebox, scrolledtext, ttk

import chest_stats

DEFAULT_LANGUAGES = "eng+script/Cyrillic+rus+ukr"
MODES = {"auto": "automatic opening", "watch": "watching your clicks"}
AUTO_ENABLED = False  # automatic opening is temporarily disabled in the GUI; the code is intact


class QueueWriter:
    def __init__(self, ui):
        self.ui = ui

    def write(self, text):
        if text:
            self.ui.put(("log", text))
        return len(text or "")

    def flush(self):
        pass

    def isatty(self):
        return False


def tray_image():
    from PIL import Image, ImageDraw

    image = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    draw = ImageDraw.Draw(image)
    draw.rounded_rectangle((6, 18, 58, 56), 6, fill=(176, 112, 24), outline=(90, 52, 8), width=3)
    draw.rectangle((6, 18, 58, 30), fill=(214, 148, 40), outline=(90, 52, 8), width=3)
    draw.rectangle((27, 26, 37, 38), fill=(250, 220, 90), outline=(90, 52, 8), width=2)
    return image


class Dialog(tk.Toplevel):
    """Modal dialog with optional text entry; `result` is the text, or None if cancelled."""

    def __init__(self, parent, title, text, entry=True, ok="OK", cancel="Cancel", initial="", image=None):
        super().__init__(parent)
        self.title(title)
        self.result = None
        self.resizable(False, False)
        ttk.Label(self, text=text, wraplength=420, justify="left").grid(
            row=0, column=0, columnspan=2, padx=12, pady=(12, 6))
        if image is not None:
            from PIL import ImageTk

            scale = max(1, min(4, 400 // max(1, image.width)))
            self.photo = ImageTk.PhotoImage(image.resize((image.width * scale, image.height * scale)))
            ttk.Label(self, image=self.photo, relief="solid").grid(row=1, column=0, columnspan=2, pady=6)
        self.entry = None
        if entry:
            self.entry = ttk.Entry(self, width=50)
            self.entry.insert(0, initial)
            self.entry.grid(row=2, column=0, columnspan=2, padx=12, pady=6)
            self.entry.bind("<Return>", lambda _: self.accept())
        buttons = ttk.Frame(self)
        buttons.grid(row=3, column=0, columnspan=2, pady=12)
        ttk.Button(buttons, text=ok, command=self.accept).pack(side="left", padx=6)
        ttk.Button(buttons, text=cancel, command=self.destroy).pack(side="left", padx=6)
        self.protocol("WM_DELETE_WINDOW", self.destroy)
        self.attributes("-topmost", True)
        self.transient(parent)
        self.grab_set()
        (self.entry or self).focus_force()

    def accept(self):
        self.result = self.entry.get().strip() if self.entry else ""
        self.destroy()


class App:
    def __init__(self):
        self.root = tk.Tk()
        self.root.title("Chest stats")
        self.root.geometry("760x440")
        self.ui = queue.Queue()
        self.stop = threading.Event()
        self.thread = None
        self.mode = "watch"
        self.dialog = None
        self.tray = None
        self.exiting = False
        self.configuring = False
        self.cancel_configure = threading.Event()
        self.capture_window = None

        top = ttk.Frame(self.root, padding=8)
        top.pack(fill="x")
        ttk.Label(top, text="OCR languages:").pack(side="left")
        self.languages = tk.StringVar(value=DEFAULT_LANGUAGES)
        ttk.Entry(top, textvariable=self.languages, width=32).pack(side="left", padx=6)
        self.auto_button = ttk.Button(top, text="Start auto", command=lambda: self.start("auto"),
                                      state="normal" if AUTO_ENABLED else "disabled")
        self.auto_button.pack(side="left", padx=2)
        self.watch_button = ttk.Button(top, text="Start watching", command=lambda: self.start("watch"))
        self.watch_button.pack(side="left", padx=2)
        self.stop_button = ttk.Button(top, text="Stop (F8)", command=self.request_stop, state="disabled")
        self.stop_button.pack(side="left", padx=2)
        self.configure_button = ttk.Button(top, text="Configure...", command=self.configure)
        self.configure_button.pack(side="left", padx=2)
        settings = ttk.Frame(self.root, padding=(8, 0))
        settings.pack(fill="x")
        self.google_enabled = tk.BooleanVar(value=chest_stats.google_enabled())
        self.google_switch = ttk.Checkbutton(
            settings, text="Use Google Drive", variable=self.google_enabled,
            command=self.change_google_setting,
        )
        self.google_switch.pack(side="left")
        ttk.Label(settings, text="Off: use local chest-summary.xlsx").pack(side="left", padx=8)
        self.status = tk.StringVar(value="Idle. Press F8 to start watching.")
        ttk.Label(self.root, textvariable=self.status, padding=(8, 0)).pack(anchor="w")
        columns = ("id", "time", "player", "timer", "status")
        table = ttk.Frame(self.root)
        table.pack(fill="both", expand=True, padx=8, pady=(8, 0))
        self.table = ttk.Treeview(table, columns=columns, show="headings", height=10)
        for name, title, width in (("id", "ID", 50), ("time", "Clicked", 150), ("player", "Player", 180),
                                   ("timer", "Timer", 70), ("status", "Status", 260)):
            self.table.heading(name, text=title)
            self.table.column(name, width=width, anchor="w")
        scroll = ttk.Scrollbar(table, command=self.table.yview)
        self.table.config(yscrollcommand=scroll.set)
        self.table.pack(side="left", fill="both", expand=True)
        scroll.pack(side="right", fill="y")
        self.menu = tk.Menu(self.root, tearoff=0)
        self.menu.add_command(label="Set timer...", command=self.set_timer)
        self.menu.add_command(label="Remember name...", command=self.remember_name)
        self.table.bind("<Button-3>", self.row_menu)
        with chest_stats.connect() as db:
            self.first_id = (db.execute("SELECT MAX(id) FROM openings").fetchone()[0] or 0) + 1
        self.log = scrolledtext.ScrolledText(self.root, state="disabled", height=8)
        self.log.pack(fill="both", expand=True, padx=8, pady=8)

        self.root.protocol("WM_DELETE_WINDOW", self.hide)
        self.root.bind("<Unmap>", lambda e: self.hide() if e.widget is self.root and self.root.state() == "iconic" else None)
        sys.stdout = sys.stderr = QueueWriter(self.ui)
        self.start_tray()
        self.start_hotkey()
        self.root.after(100, self.pump)
        self.refresh_table()

    def refresh_table(self):
        try:
            if not self.exiting:
                self.fill_table()
        finally:
            if not self.exiting:
                self.root.after(2000, self.refresh_table)

    def fill_table(self):
        try:
            db = sqlite3.connect(chest_stats.DATABASE, timeout=1)
            try:
                rows = db.execute(
                    """SELECT id, clicked_at, COALESCE(player, ''), COALESCE(suggestion, ''),
                              timer_seconds, problem, timer_problem, excluded
                       FROM openings WHERE id >= ? ORDER BY id DESC LIMIT 300""",
                    (self.first_id,)).fetchall()
            finally:
                db.close()
        except sqlite3.Error:
            return
        shown = []
        for event_id, clicked_at, player, suggestion, seconds, problem, timer_problem, excluded in rows:
            if excluded:
                status = "Discarded"
            elif problem or timer_problem:
                status = "REVIEW: " + "; ".join(issue for issue in (problem, timer_problem) if issue)
            else:
                status = "OK"
            timer = f"{seconds // 3600}h {seconds % 3600 // 60}m" if seconds is not None else ""
            shown.append((event_id, clicked_at.replace("T", " ")[:19],
                          player or (f"({suggestion}?)" if suggestion else "(unresolved)"), timer, status))
        if shown != getattr(self, "shown", None):
            self.shown = shown
            selected = (self.table.selection() or [None])[0]
            self.table.delete(*self.table.get_children())
            for row in shown:
                self.table.insert("", "end", iid=str(row[0]), values=row)
            if selected and self.table.exists(selected):
                self.table.selection_set(selected)

    def row_menu(self, event):
        row = self.table.identify_row(event.y)
        if row:
            self.table.selection_set(row)
            self.menu.tk_popup(event.x_root, event.y_root)

    def selected_record(self):
        selection = self.table.selection()
        if not selection:
            return None
        return int(selection[0]), self.table.item(selection[0], "values")

    def edit_record(self, action):
        try:
            with chest_stats.connect() as db:
                action(db)
        except (ValueError, OSError, sqlite3.Error) as error:
            print(f"Error: {error}")
        self.fill_table()

    def set_timer(self):
        record = self.selected_record()
        if record is None:
            return
        event_id, values = record
        text = self.modal("Set timer", f'Countdown shown for #{event_id}, e.g. "9h 37m" or "09:37:00".',
                          initial=values[3])
        if text:
            self.edit_record(lambda db: chest_stats.set_timer_or_day(db, event_id, timer=text))

    def remember_name(self):
        record = self.selected_record()
        if record is None:
            return
        event_id, values = record
        guess = values[2] if not values[2].startswith("(") else values[2].strip("(?)")
        name = self.modal("Remember name",
                          f"Correct player name for #{event_id}. This exact name image will be "
                          "recognized automatically in future.", initial=guess)
        if name:
            self.edit_record(lambda db: chest_stats.change_record(db, event_id, player=name, remember=True))

    def start_tray(self):
        import pystray

        def post(function):
            return lambda *_: self.ui.put(("call", function))

        menu = pystray.Menu(
            pystray.MenuItem("Show", post(self.show), default=True),
            pystray.MenuItem("Start auto", post(lambda: self.start("auto")), enabled=AUTO_ENABLED),
            pystray.MenuItem("Start watching", post(lambda: self.start("watch"))),
            pystray.MenuItem("Stop (F8)", post(self.request_stop)),
            pystray.MenuItem("Configure...", post(self.configure)),
            pystray.MenuItem("Exit", post(self.exit)),
        )
        self.tray = pystray.Icon("chest-stats", tray_image(), "Chest stats", menu)
        self.tray.run_detached()

    def start_hotkey(self):
        from pynput import keyboard

        self.hotkey = keyboard.Listener(
            on_press=lambda key: self.ui.put(("call", self.toggle)) if key == keyboard.Key.f8 else None)
        self.hotkey.daemon = True
        self.hotkey.start()

    def notify(self, message):
        try:
            self.tray.notify(message, "Chest stats")
        except Exception:
            pass

    def show(self):
        self.root.deiconify()
        self.root.lift()
        self.root.attributes("-topmost", True)
        self.root.after(200, lambda: self.root.attributes("-topmost", False))

    def hide(self):
        self.root.withdraw()

    def toggle(self):
        if self.configuring:
            return
        if self.running():
            self.request_stop()
        elif self.dialog is None:
            self.start(self.mode)

    def request_stop(self):
        if self.running():
            self.stop.set()
            self.status.set("Stopping...")

    def running(self):
        return self.thread is not None and self.thread.is_alive()

    def change_google_setting(self):
        enabled = self.google_enabled.get()
        self.google_enabled.set(not enabled)
        self.google_switch.config(state="disabled")
        threading.Thread(target=self.change_google_setting_work, args=(enabled,), daemon=True).start()

    def change_google_setting_work(self, enabled):
        saved = False
        error = None
        try:
            chest_stats.set_google_enabled(enabled)
            saved = True
            db = chest_stats.connect()
            try:
                chest_stats.save_summary(db)
            finally:
                db.close()
        except (OSError, RuntimeError, ValueError, sqlite3.Error, ImportError) as problem:
            error = str(problem)
        self.ui.put(("google_setting_changed", enabled, saved, error))

    def finish_google_setting(self, enabled, saved, error):
        self.google_enabled.set(enabled if saved else not enabled)
        self.google_switch.config(state="normal")
        if error:
            messagebox.showerror("Google Drive setting", error, parent=self.root)
        elif saved:
            print("Google Drive enabled." if enabled else "Google Drive disabled; using local Excel.")

    def set_running(self, running):
        busy = running or self.configuring
        self.auto_button.config(state="normal" if AUTO_ENABLED and not busy else "disabled")
        self.watch_button.config(state="disabled" if busy else "normal")
        self.configure_button.config(state="disabled" if busy else "normal")
        self.stop_button.config(state="normal" if running else "disabled")

    def configure(self):
        if self.running() or self.configuring:
            return
        self.configuring = True
        self.cancel_configure = threading.Event()
        self.set_running(False)
        self.status.set("Configuring: follow the prompt window (F9 records a point).")
        self.hide()
        threading.Thread(target=self.configure_work, daemon=True).start()

    def capture_point(self, label):
        from pynput import keyboard

        done = threading.Event()
        position = []

        def on_press(key):
            if key == keyboard.Key.f9:
                position.append(chest_stats.cursor_position())
                done.set()

        listener = keyboard.Listener(on_press=on_press)
        listener.start()
        self.ui.put(("capture", label))
        try:
            while not done.wait(0.1):
                if self.cancel_configure.is_set():
                    raise RuntimeError("Configuration cancelled")
        finally:
            listener.stop()
        return position[0]

    def configure_work(self):
        try:
            chest_stats.configure(self.capture_point)
            print(f"Saved calibration to {chest_stats.CONFIG}")
        except (OSError, RuntimeError, ValueError) as error:
            print(f"Error: {error}")
        finally:
            self.ui.put(("configured",))

    def show_capture(self, label):
        if self.capture_window is None:
            window = tk.Toplevel(self.root)
            window.title("Configure")
            window.attributes("-topmost", True)
            window.resizable(False, False)
            window.protocol("WM_DELETE_WINDOW", self.cancel_configure.set)
            self.capture_label = ttk.Label(window, wraplength=360, justify="left")
            self.capture_label.pack(padx=12, pady=(12, 6))
            ttk.Label(window, text="Press F9 to record the mouse position.").pack(padx=12)
            ttk.Button(window, text="Cancel", command=self.cancel_configure.set).pack(pady=10)
            window.geometry(f"+20+{window.winfo_screenheight() - 220}")
            self.capture_window = window
        self.capture_label.config(text=label)
        self.capture_window.lift()

    def end_configure(self):
        if self.capture_window is not None:
            self.capture_window.destroy()
            self.capture_window = None
        self.configuring = False
        self.set_running(False)
        self.status.set("Idle. Press F8 to start watching.")
        self.notify("Configuration finished")
        self.show()

    def start(self, mode):
        if self.running() or (mode == "auto" and not AUTO_ENABLED):
            return
        self.mode = mode
        self.stop = threading.Event()
        languages = self.languages.get().strip() or "eng"
        tessdata = Path(__file__).parent / "tessdata"
        self.thread = threading.Thread(
            target=self.work, args=(mode, languages, tessdata if tessdata.is_dir() else None, self.stop),
            daemon=True)
        self.set_running(True)
        self.status.set(f"Running: {MODES[mode]}. Press F8 to stop.")
        self.thread.start()
        self.hide()
        self.notify(f"Running ({MODES[mode]}). Press F8 to stop.")

    def work(self, mode, languages, tessdata, stop):
        try:
            with chest_stats.tracker_lock():
                if mode == "auto":
                    chest_stats.automate(languages, tessdata, stop, self.prompt)
                else:
                    chest_stats.watch(languages, tessdata, stop,
                                      lambda *record: self.ui.put(("review", *record)))
        except (OSError, RuntimeError, ValueError, sqlite3.Error, ImportError) as error:
            print(f"Error: {error}")
        finally:
            self.ui.put(("finished", stop.is_set()))

    def prompt(self, text, stop):
        reply = queue.Queue()
        self.ui.put(("prompt", text, reply))
        while not stop.is_set():
            try:
                return reply.get(timeout=0.1)
            except queue.Empty:
                pass
        self.ui.put(("close_dialog",))
        return ""

    def modal(self, *args, **kwargs):
        self.show()
        self.dialog = Dialog(self.root, *args, **kwargs)
        self.root.wait_window(self.dialog)
        result, self.dialog = self.dialog.result, None
        return result

    def pump(self):
        try:
            while True:
                message = self.ui.get_nowait()
                kind = message[0]
                if kind == "log":
                    self.log.config(state="normal")
                    self.log.insert("end", message[1])
                    if int(self.log.index("end-1c").split(".")[0]) > 1000:
                        self.log.delete("1.0", "200.0")
                    self.log.see("end")
                    self.log.config(state="disabled")
                elif kind == "call":
                    message[1]()
                elif kind == "prompt":
                    self.notify("Input needed")
                    answer = self.modal("Input needed", message[1].replace(" (or press Enter to stop)", "")
                                        + "\n\nCancel stops automation.")
                    message[2].put(answer or "")
                    if self.running() and not self.stop.is_set():
                        self.hide()
                elif kind == "review":
                    self.review_record(*message[1:])
                elif kind == "capture":
                    self.show_capture(message[1])
                elif kind == "configured":
                    self.end_configure()
                elif kind == "google_setting_changed":
                    self.finish_google_setting(*message[1:])
                elif kind == "close_dialog":
                    if self.dialog is not None:
                        self.dialog.destroy()
                elif kind == "finished":
                    self.finished(message[1])
        except queue.Empty:
            pass
        finally:
            if not self.exiting:
                self.root.after(100, self.pump)

    def record_images(self, event_id):
        import io

        from PIL import Image

        with chest_stats.connect() as db:
            row = db.execute("SELECT suggestion, confidence, screenshot, timer_screenshot FROM openings "
                             "WHERE id = ?", (event_id,)).fetchone()
        if row is None:
            return None, None, None, None
        name, confidence, name_image, timer_image = row
        load = lambda blob: Image.open(io.BytesIO(blob)).convert("RGB") if blob else None
        return name, confidence, load(name_image), load(timer_image)

    def review_record(self, event_id, player, problem, timer_problem):
        self.notify(f"#{event_id} needs input")
        name, confidence, name_image, timer_image = self.record_images(event_id)
        if timer_problem:
            read = re.search(r"\((.+)\)\s*$", timer_problem)
            read = read.group(1) if read else ""
            try:
                chest_stats.parse_timer(read)
                guess = read
            except ValueError:
                guess = ""
            text = self.modal("Timer needs input",
                              f'#{event_id}: {timer_problem}\nI read: {read or "(nothing)"}\n'
                              'Enter the countdown shown in the game, e.g. "9h 37m". '
                              'Cancel leaves it in review.', initial=guess, image=timer_image)
            if text:
                self.edit_record(lambda db: chest_stats.set_timer_or_day(db, event_id, timer=text))
        if problem:
            sure = f" (confidence {confidence:.0f})" if confidence is not None else ""
            text = self.modal("Name needs input",
                              f"#{event_id}: {problem}\nI read: {name or '(nothing)'}{sure}\n"
                              "Enter the player name. Cancel leaves it in review.",
                              initial=name or "", image=name_image)
            if text:
                self.edit_record(lambda db: chest_stats.change_record(db, event_id, player=text))
        if self.running() and not self.stop.is_set():
            self.hide()

    def finished(self, stopped):
        self.set_running(False)
        self.status.set("Stopped. Waiting for you to resume." if stopped else "Idle")
        if not stopped or self.exiting:
            self.notify("Finished")
            self.show()
            return
        self.notify("Stopped")
        if self.mode == "watch":
            self.status.set("Stopped. Press F8 to resume watching.")
            return
        self.resume_prompt()

    def resume_prompt(self):
        try:
            with chest_stats.connect() as db:
                last = db.execute(
                    "SELECT id, COALESCE(player, suggestion) FROM openings ORDER BY id DESC LIMIT 1").fetchone()
        except sqlite3.Error as error:
            last = None
            print(f"Error: {error}")
        text = "Stopped. Check the game and put it back on the list before resuming."
        if last:
            text += (f"\n\nLast record #{last[0]}: {last[1] or '(unresolved)'}.\n"
                     "Enter a corrected name, or type discard to exclude it. Leave blank to keep it.")
        dialog_entry = last is not None
        answer = self.modal("Resume?", text, entry=dialog_entry, ok="Resume", cancel="Stay stopped")
        if answer is None:
            self.show()
            return
        if last and answer:
            try:
                with chest_stats.connect() as db:
                    if answer.casefold() == "discard":
                        chest_stats.change_record(db, last[0], exclude=True)
                    else:
                        chest_stats.change_record(db, last[0], player=answer)
            except (ValueError, OSError, sqlite3.Error) as error:
                print(f"Error: {error}")
        self.start(self.mode)

    def exit(self):
        self.exiting = True
        self.cancel_configure.set()
        self.stop.set()
        self.hotkey.stop()
        self.tray.stop()
        self.root.destroy()

    def run(self):
        self.root.mainloop()


def main():
    if sys.platform != "win32":
        raise RuntimeError("The GUI is supported only on Windows")
    ctypes.windll.user32.SetProcessDPIAware()
    with chest_stats.tracker_lock("ChestStatsGui", "The chest tracker GUI is already running (check the tray)."):
        App().run()
    # Leftover tray, keyboard-listener or OCR threads must not keep the process alive.
    sys.stdout, sys.stderr = sys.__stdout__, sys.__stderr__
    os._exit(0)


if __name__ == "__main__":
    try:
        main()
    except (OSError, RuntimeError, ValueError, ImportError) as error:
        ctypes.windll.user32.MessageBoxW(0, str(error), "Chest stats", 0x10)
        sys.exit(1)
