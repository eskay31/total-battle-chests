# Total Battle chest stats

This Windows program counts the **contributor** shown in a gift's "From"
field, not the player opening the gift. Manual mode observes your clicks;
optional automatic mode controls the mouse to open gifts.
The screen-reading approach is inspired by
[totalbattle.bot](https://github.com/g-stefan/totalbattle.bot).

## Setup

1. Install Python 3.9 or newer and
   [Tesseract OCR](https://github.com/UB-Mannheim/tesseract/wiki) for Windows.
   Ensure `tesseract --version` works in a new terminal (add its install
   directory to PATH if necessary).
2. In a terminal, run:

   ```powershell
   cd G:\total-battle-stats
   python -m venv .venv
   .\.venv\Scripts\python.exe -m pip install -r requirements.txt
   .\.venv\Scripts\python.exe chest_stats.py configure
   ```

3. Open the English-language clan gift list in the desktop game. Keep it
   visible alongside the focused terminal. When prompted, move the mouse
   over the game **without clicking** and press Enter on the keyboard:
   - Mark the top-left and bottom-right corners of a narrow box around the
     **first gift's contributor name only**, excluding "From:". Leave room
     for longer player names and a few pixels above and below the letters,
     but do not include other text or the Open button.
   - Mark the top-left and bottom-right corners of that same gift's **Open
     button only**. Do not select the entire gift window.
   - Mark the top-left and bottom-right corners of the same gift's countdown
     text (for example `9h 37m`), including all digits and letters with a
     little space around them. Do not include the hourglass icon.

   The boxes must not overlap. Existing users must run `configure` again to
   add the timer. If the game window or terminal moves, or the display scale
   changes, configure again.
4. Run `.\.venv\Scripts\python.exe chest_stats.py watch`, then click that Open button yourself.
   Wait at least a second between openings so the next name can be captured.
   Press Ctrl+C in the terminal to stop. Keep the game and button in the same
   position and unobscured. Re-run `configure` if window position, resolution,
   display scaling, or layout changes.

## Automatic opening

Stop any existing watcher first, including watchers started before this
version. The automatic mode and current watcher cannot run simultaneously.
Use the same calibration as above (name, Open button, timer); no other
calibration is needed. Open the gift list you want to process (Gifts or
Triumphal Gifts), then run:

```powershell
.\.venv\Scripts\python.exe chest_stats.py auto --tessdata-dir .\tessdata --languages eng+script/Cyrillic+rus+ukr
```

Automatic mode only processes the list that is currently shown. It does not
read gift counters or switch tabs. It assumes each click opens the chest and
counts it, then continues until no Open button is visible. To process the other
list, switch to it in the game and start automatic mode again yourself.

Keep the game visible and unobscured, and focus the game when prompted.
**Press F8 anywhere for an emergency stop**, or Ctrl+C in the terminal. F8
prevents further clicks but cannot undo a click already in progress. Do not
manually open gifts or move the mouse while automatic mode is running.

For each gift, the program reads the name and timer before clicking. If either
cannot be read reliably, it prompts for that value in the terminal; check the
game and enter it, or press Enter to stop. After a correction, focus the game
again. It rechecks the screen before clicking; a changed, obscured, or
unreadable screen stops automation without opening that gift. After each click
it waits for the name, timer, or Open button to change. If nothing changes
within 5 seconds, automation stops; the chest was already counted, so check the
game and run `discard ID` for that record if it did not open. OCR can still
confidently misread text; check records and correct mistakes.

## Tray GUI

Run `.\.venv\Scripts\pythonw.exe chest_gui.py` (no console window). The
window offers **Start auto** and **Start watching**; once started it hides to
the system tray, and closing or minimizing the window also hides it. Use the
tray icon to show the window, start, stop, or exit. **F8 stops** the current
run without exiting the program. After a stop, a dialog lets you correct or
`discard` the last record, then **Resume** or **Stay stopped**. Name and timer
prompts also appear as dialogs (Cancel stops). Run `pip install -r
requirements.txt` again to add the tray dependency.

## Reports and corrections

```powershell
.\.venv\Scripts\python.exe chest_stats.py report
.\.venv\Scripts\python.exe chest_stats.py review
.\.venv\Scripts\python.exe chest_stats.py history
.\.venv\Scripts\python.exe chest_stats.py image 12 name.png
.\.venv\Scripts\python.exe chest_stats.py image 12 timer.png --timer
.\.venv\Scripts\python.exe chest_stats.py assign 12 "Player Name"
.\.venv\Scripts\python.exe chest_stats.py set-timer 12 "9h 37m"
.\.venv\Scripts\python.exe chest_stats.py set-day 12 2026-12-05
.\.venv\Scripts\python.exe chest_stats.py remember 12 "Player Alias"
.\.venv\Scripts\python.exe chest_stats.py discard 12
```

`report` shows counts by exact player name, the number of distinct players,
and the number awaiting review. Counts persist in `chests.sqlite3` next to the
script. The player totals are also saved automatically to `chest-summary.csv`
in the same folder after each click, assignment, or discard. The CSV has
`Player` and `Chests` columns and excludes unresolved and discarded clicks.
The configured Google spreadsheet is updated at the same time. It has one
tab per day with recorded chests,
named for the date the period starts:
each period runs from 12:00 p.m. local time up to, but not including, 12:00
p.m. the next day. The elapsed time is calculated as 20 hours minus the
displayed countdown, then subtracted from the click time to select the period.
For example, a click at 5:00 p.m. with a timer of `16h 0m` is assigned to
1:00 p.m. and belongs to today's noon period. A timer displayed as `9h 37m`
is treated as exactly 9 hours and 37 minutes remaining; the display does not
show seconds. The subtraction accounts for daylight-saving changes. Existing
records with saved timers are recalculated once when the database is opened;
manually selected days are preserved. If the timer is missing, invalid, above 20
hours, shown in a format other than hours and minutes or `HH:MM:SS`, or has
low OCR confidence, the record goes to review and is excluded from both the
CSV and spreadsheet until corrected. This includes earlier records with a stored
timer failure. Older records with no timer reading or failure continue to use
their click times. Unresolved and discarded clicks are excluded.
The spreadsheet's `Members` tab (one name per column A cell; an optional header
such as `Members` is ignored) is the roster and is never modified. Each day
tab lists every member, including those with
0 chests, followed by any non-members who opened chests. OCR names are matched
to the roster case-insensitively: an exact match is accepted even with
mediocre OCR confidence (at least 40), and a close, unambiguous match (for
example `A1ice` for `Alice`) is accepted when OCR is otherwise confident.
Otherwise the closest member is only offered as the suggestion for review.
Names not on the roster are still recorded as read. Roster changes are picked
up at the next successful sync. If the roster cannot be read or is empty, the
spreadsheet is not updated; the last successfully read roster remains in memory.
Each sync replaces values in columns A and B of date-named tabs, including
existing date tabs, with counts from the database. Other columns and non-date
tabs are left alone. Do not enter manual data in those report columns.

Set `google_sheet_url` and `google_credentials_file` in `config.json`. The URL
must point to a native Google Sheet, using its Google Sheets or Drive sharing
URL; the key path may be absolute or relative to the
program directory. Copy `config.example.json` to `config.json` if needed.
Restart the GUI after editing it. The Google service account needs Editor access
and the Sheets API enabled. Keep the key file private and out of Git; put only
its path in `config.json`, not its contents. `config.json` is ignored by Git.
Install updated requirements with
`.\.venv\Scripts\python.exe -m pip install -r requirements.txt`.
Google Drive is disabled by default; enable **Use Google Drive** in the GUI to
sync to Google. When disabled, the program uses `chest-summary.xlsx` instead.
In local mode, both the roster and daily reports come from that workbook, and
the program makes no Google requests. The workbook's `Members` tab is
preserved. The switch is saved across restarts and also applies to command-line
operations. When switching back on, the spreadsheet is rebuilt from the local
database, including records collected while Google was off. The switch is stored
separately in `chest-settings.json`; screen calibration remains in
`screen-config.json`.
Running `report` or starting `watch` also rebuilds the CSV and Google reports
from the database, which remains the source of truth. If either update fails,
the program warns you and continues recording locally. While watching, it retries
failed updates after each click and every five seconds when idle; it reports
when the update succeeds. If the watcher is stopped, run `report` or restart it
to retry. Google sync requires an internet connection and can delay processing
while a request is in progress. `chest-summary.xlsx` is updated only in local mode.
`history` displays record IDs and OCR suggestions, including excluded
clicks. `review` lists records with an unresolved name or timer. `image`
exports the captured name crop without overwriting an existing file; add
`--timer` to export the timer crop. Timer crops from before this feature are
not available. Use `assign` to correct a name and `set-timer` to enter the
displayed countdown; both issues must be resolved before the chest is counted.
If the timer cannot be recovered, `set-day` sets the noon-period **start date**
directly. `assign` also restores a discarded record; `discard` excludes an
accidental click from reports. Images are stored in the local database so they
can be reviewed later.

If you cannot type a player's exact name, `remember ID "Player Alias"` assigns
the alias to that record and saves its captured image. Future clicks with a
**byte-identical** name image use the same alias without OCR. Check the image
first with `image ID name.png`; only remember it if it clearly belongs to that
player. This does not update earlier records. Changes in display, position,
background, or text can produce a different image, which goes through OCR and
review as usual. If two names look identical they cannot be distinguished by
image matching; avoid remembering such images. Use `remember` again on that
same image to change its alias for future clicks. Existing records keep their
previous names until corrected with `assign`.

If OCR repeatedly finds no player name, use `review` to find an ID and
`image ID name.png` to inspect its captured area. If the image shows more than
the contributor name, recalibrate. Existing failed records are not automatically
reprocessed; use `assign` to correct a record or `discard` to exclude it.

## Non-English names

The default OCR model is English. To use additional Tesseract models, place
their `.traineddata` files in a `tessdata` directory together with
`eng.traineddata`. For example, download
[Cyrillic.traineddata](https://raw.githubusercontent.com/tesseract-ocr/tessdata_fast/main/script/Cyrillic.traineddata)
to `tessdata\script\Cyrillic.traineddata`,
[rus.traineddata](https://raw.githubusercontent.com/tesseract-ocr/tessdata_fast/main/rus.traineddata)
and [ukr.traineddata](https://raw.githubusercontent.com/tesseract-ocr/tessdata_fast/main/ukr.traineddata)
to `tessdata`, and copy `eng.traineddata` from your Tesseract installation into
`tessdata`. Then start:

```powershell
.\.venv\Scripts\python.exe chest_stats.py watch --tessdata-dir .\tessdata --languages eng+script/Cyrillic+rus+ukr
```

Add other [Tesseract language or script models](https://github.com/tesseract-ocr/tessdata_fast)
to the directory and specify their names separated by `+`. English data is
always required for comparison. Missing models are reported at startup.
Multilingual OCR is slower and is not guaranteed to recognize every name,
especially mixed-script names and visually similar letters. When English and
multilingual results disagree, the click is kept for review even if confidence
is high; inspect the crop and use `assign` with the exact name. Other incorrect
results are still possible, so audit `history`.

**Limitations:** In manual mode, a click inside the configured button is
recorded as an *attempt*, not proof that the game opened a chest. Clicks on
another window at the same screen coordinates can also be recorded. Review
and discard failed or accidental attempts. OCR can confidently misread names, so audit `history`
and correct mistakes with `assign`. A stale or missing screenshot, a rapid
subsequent click, or low OCR confidence produces an unresolved record rather
than guessing; assign it manually. Counts cannot include openings made while
the program is stopped or outside the selected button. No game connection is
made, and no history before monitoring starts is available.
