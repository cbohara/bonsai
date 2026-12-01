# /// script
# requires-python = ">=3.12"
# dependencies = ["rich"]
# ///
"""bonsai: terminal Pomodoro + time tracker with a garden."""

import argparse
import csv
import math
import os
import select
import sqlite3
import subprocess
import sys
import termios
import threading
import time
import tty
from contextlib import contextmanager
from datetime import date, datetime, timedelta
from datetime import time as dtime
from pathlib import Path

from rich import box
from rich.console import Console, Group
from rich.live import Live
from rich.markup import escape
from rich.panel import Panel
from rich.progress_bar import ProgressBar
from rich.table import Table
from rich.text import Text

SOUND_FILE = "/System/Library/PrivateFrameworks/ToneLibrary.framework/Versions/A/Resources/Ringtones/Sonar.m4r"
DING_REPEATS = 3
DING_GAP_S = 1.5
VOLUME = 1.0
DEFAULT_MINUTES = 30
WORK_CAP_H = 40
DEFAULT_EMOJIS = ["🍄", "🌻", "🌷", "🌼", "🌸", "🍀", "🌺", "🪻"]

WORK_EMOJI = "🌵"
WORK_COLOR = "light_coral"
LIFE_COLOR = "green"
TICK_S = 0.25

SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions (
  id            INTEGER PRIMARY KEY,
  tag           TEXT NOT NULL,
  start         TEXT NOT NULL,
  end           TEXT NOT NULL,
  planned_min   INTEGER NOT NULL,
  actual_min    REAL NOT NULL,
  completed     INTEGER NOT NULL,
  source        TEXT NOT NULL DEFAULT 'timer'
);
CREATE TABLE IF NOT EXISTS tags (name TEXT PRIMARY KEY, emoji TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT);
"""
SESSION_COLS = ["id", "tag", "start", "end", "planned_min", "actual_min", "completed", "source"]

# 3-row block font for the live countdown.
BIG_DIGITS = {
    "0": ("█▀█", "█ █", "▀▀▀"), "1": (" ▀█", "  █", "  ▀"), "2": ("▀▀█", "█▀▀", "▀▀▀"),
    "3": ("▀▀█", " ▀█", "▀▀▀"), "4": ("█ █", "▀▀█", "  ▀"), "5": ("█▀▀", "▀▀█", "▀▀▀"),
    "6": ("█▀▀", "█▀█", "▀▀▀"), "7": ("▀▀█", "  █", "  ▀"), "8": ("█▀█", "█▀█", "▀▀▀"),
    "9": ("█▀█", "▀▀█", "▀▀▀"), ":": (" ", "▀", "▀"),
}


# --- pure logic -------------------------------------------------------------

def plants_for_session(actual_min: float, completed: bool) -> int:
    if not completed:
        return 0
    return max(1, int(actual_min // 30))


def plant_trail(progress: float, emoji: str) -> str:
    """A row of 4 dots that fill with sprouts as the session runs; the last spot becomes the
    tag's plant only when the session finishes. Stopping just freezes the row."""
    filled = sum(progress >= at for at in (0.25, 0.5, 0.75, 1.0))
    spots = ["🌱"] * filled + ["·"] * (4 - filled)
    if filled == 4:
        spots[3] = emoji
    return " ".join(spots)


def week_bounds(d: date) -> tuple[date, date]:
    monday = d - timedelta(days=d.weekday())
    return monday, monday + timedelta(days=6)


def session_date(start_iso: str) -> date:
    return date.fromisoformat(start_iso[:10])


def prev_weekday(d: date) -> date:
    d -= timedelta(days=1)
    while d.weekday() >= 5:
        d -= timedelta(days=1)
    return d


def current_streak(completed_dates: set[date], today: date) -> int:
    d = today if today in completed_dates else today - timedelta(days=1)
    while d.weekday() >= 5:
        d -= timedelta(days=1)
    n = 0
    while d in completed_dates:
        n += 1
        d = prev_weekday(d)
    return n


def best_streak(completed_dates: set[date]) -> int:
    runs = {}
    for d in sorted(x for x in completed_dates if x.weekday() < 5):
        runs[d] = runs.get(prev_weekday(d), 0) + 1
    return max(runs.values(), default=0)


def next_default_emoji(used: list[str]) -> str:
    for e in DEFAULT_EMOJIS:
        if e not in used:
            return e
    return DEFAULT_EMOJIS[len(used) % len(DEFAULT_EMOJIS)]


def validate_tag_emoji(name: str, emoji: str) -> None:
    if name == "work":
        raise ValueError("work is always 🌵 and can't be changed")
    if emoji == WORK_EMOJI:
        raise ValueError("🌵 is reserved for work")


def garden_row(plants: list[tuple[str, int]], emojis: dict[str, str]) -> str:
    work = [WORK_EMOJI] * sum(n for tag, n in plants if tag == "work")
    life = {}
    for tag, n in plants:
        if tag != "work":
            life[tag] = life.get(tag, 0) + n
    life_plants = [emojis.get(tag, "🌱") for tag, n in life.items() for _ in range(n)]
    return "   ".join(part for part in (" ".join(work), " ".join(life_plants)) if part)


def bar_color(work_hours: float) -> str:
    if work_hours < 32:
        return "green"
    if work_hours < 38:
        return "yellow"
    return "red"


def cap_warning(work_hours: float) -> str | None:
    if work_hours < 38:
        return None
    return f"Heads-up: {work_hours:.1f}h of work this week, cap is {WORK_CAP_H}h."


def actual_minutes(start_ts: float, end_ts: float, planned_min: int) -> float:
    return float(min(planned_min, (end_ts - start_ts) / 60))


def overlapping(sessions: list[dict], start: datetime, end: datetime) -> list[dict]:
    """Sessions whose time range overlaps [start, end). Touching ends don't count."""
    return [s for s in sessions
            if datetime.fromisoformat(s["start"]) < end and start < datetime.fromisoformat(s["end"])]


def resolve_tag(tag: str) -> str:
    return "work" if tag == "w" else tag


# --- DB layer ---------------------------------------------------------------

def db_path() -> Path:
    env = os.environ.get("BONSAI_DB")
    return Path(env) if env else Path.home() / ".bonsai" / "bonsai.db"


def init_db(path: Path) -> sqlite3.Connection:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.executescript(SCHEMA)
    return conn


def get_tags(conn) -> dict[str, str]:
    return dict(conn.execute("SELECT name, emoji FROM tags ORDER BY rowid"))


def emoji_for(tag: str, tags: dict[str, str]) -> str:
    return WORK_EMOJI if tag == "work" else tags.get(tag, "🌱")


def ensure_tag(conn, name: str) -> None:
    if name == "work":
        return
    tags = get_tags(conn)
    if name in tags:
        return
    conn.execute("INSERT INTO tags (name, emoji) VALUES (?, ?)",
                 (name, next_default_emoji(list(tags.values()))))
    conn.commit()


def set_tag_emoji(conn, name: str, emoji: str) -> None:
    validate_tag_emoji(name, emoji)
    conn.execute("INSERT INTO tags (name, emoji) VALUES (?, ?)"
                 " ON CONFLICT(name) DO UPDATE SET emoji = excluded.emoji", (name, emoji))
    conn.commit()


def get_setting(conn, key: str) -> str | None:
    row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
    return row[0] if row else None


def set_setting(conn, key: str, value: str) -> None:
    conn.execute("INSERT INTO settings (key, value) VALUES (?, ?)"
                 " ON CONFLICT(key) DO UPDATE SET value = excluded.value", (key, value))
    conn.commit()


def fetch_sessions(conn, first: date | None = None, last: date | None = None) -> list[dict]:
    sql = f"SELECT {', '.join(SESSION_COLS)} FROM sessions"
    params = ()
    if first is not None:
        sql += " WHERE substr(start, 1, 10) BETWEEN ? AND ?"
        params = (first.isoformat(), last.isoformat())
    sql += " ORDER BY start, id"
    return [dict(zip(SESSION_COLS, r)) for r in conn.execute(sql, params)]


def last_session(conn) -> dict | None:
    row = conn.execute(f"SELECT {', '.join(SESSION_COLS)} FROM sessions ORDER BY id DESC LIMIT 1").fetchone()
    return dict(zip(SESSION_COLS, row)) if row else None


def get_session(conn, session_id: int) -> dict | None:
    row = conn.execute(f"SELECT {', '.join(SESSION_COLS)} FROM sessions WHERE id = ?", (session_id,)).fetchone()
    return dict(zip(SESSION_COLS, row)) if row else None


def delete_session(conn, session_id: int) -> None:
    conn.execute("DELETE FROM sessions WHERE id = ?", (session_id,))
    conn.commit()


def add_session(conn, tag: str, start: datetime, end: datetime, planned_min: int,
                actual_min: float, completed: bool, source: str) -> int:
    cur = conn.execute(
        "INSERT INTO sessions (tag, start, end, planned_min, actual_min, completed, source)"
        " VALUES (?, ?, ?, ?, ?, ?, ?)",
        (tag, start.isoformat(timespec="seconds"), end.isoformat(timespec="seconds"),
         planned_min, actual_min, int(completed), source))
    conn.commit()
    return cur.lastrowid


def hours(sessions: list[dict], group: str | None = None) -> float:
    """Hours over sessions; group is 'work', 'life', a tag name, or None for all."""
    def match(tag):
        if group is None:
            return True
        if group == "life":
            return tag != "work"
        return tag == group
    return sum(s["actual_min"] for s in sessions if match(s["tag"])) / 60


def grows_plants(s: dict) -> bool:
    """`bonsai log` sessions count toward hours but never plant."""
    return bool(s["completed"]) and s["source"] != "manual"


def day_plants(sessions: list[dict]) -> list[tuple[str, int]]:
    return [(s["tag"], plants_for_session(s["actual_min"], s["completed"])) for s in sessions]


# --- side-effect seams ------------------------------------------------------

def big_time(seconds: float) -> Text:
    mm, ss = divmod(max(0, math.ceil(seconds)), 60)
    chars = f"{mm:02d}:{ss:02d}"
    rows = [" ".join(BIG_DIGITS[c][i] for c in chars) for i in range(3)]
    return Text("\n".join(rows), style="bold")


def timer_view(tag: str, emoji: str, remaining: float, total: float, stopped: bool = False) -> Panel:
    progress = min(1.0, max(0.0, 1 - remaining / total))
    color = WORK_COLOR if tag == "work" else LIFE_COLOR
    return Panel(
        Group(
            Text(tag, style=f"bold {color}"),
            Text(""),
            big_time(remaining),
            Text(""),
            ProgressBar(total=total, completed=total - remaining, width=40, complete_style=color),
            Text(""),
            Text(plant_trail(progress, emoji)),
        ),
        title="bonsai", subtitle=None if stopped else "q to stop", expand=False, padding=(1, 4),
    )


def is_stop_key(ch: str) -> bool:
    return ch.lower() in ("q", "\x1b")


def stdin_is_tty() -> bool:
    try:
        return sys.stdin.isatty()
    except (AttributeError, OSError, ValueError):
        return False


def stop_key_pressed() -> bool:
    """Non-blocking: True if q or Esc was pressed since the last check."""
    if not stdin_is_tty():
        return False
    try:
        if not select.select([sys.stdin], [], [], 0)[0]:
            return False
        return is_stop_key(os.read(sys.stdin.fileno(), 1).decode(errors="ignore"))
    except (OSError, ValueError):
        return False


@contextmanager
def single_keys():
    """Let the timer read single keypresses; Ctrl+C still works. Drops leftover input on exit."""
    if not stdin_is_tty():
        yield
        return
    fd = sys.stdin.fileno()
    old = termios.tcgetattr(fd)
    try:
        tty.setcbreak(fd)
        yield
    finally:
        termios.tcsetattr(fd, termios.TCSAFLUSH, old)


def session_status(s: dict) -> str:
    """Label for a row with completed = 0: ran full length means the focus check said no."""
    return "not focused" if s["actual_min"] >= s["planned_min"] else "stopped"


def run_timer(planned_min: int, tag: str, emoji: str,
              clock=time.time, sleep=time.sleep) -> tuple[float, float, bool]:
    total = planned_min * 60
    start_ts = clock()
    deadline = start_ts + total
    now, completed = start_ts, False
    with single_keys(), Live(timer_view(tag, emoji, total, total), console=Console(),
                             auto_refresh=False) as live:
        try:
            while True:
                now = clock()
                if now >= deadline:
                    completed = True
                    break
                live.update(timer_view(tag, emoji, deadline - now, total), refresh=True)
                sleep(TICK_S)
                if stop_key_pressed():
                    now = clock()
                    break
        except KeyboardInterrupt:
            now = clock()
        live.update(timer_view(tag, emoji, max(0.0, deadline - now), total, stopped=not completed),
                    refresh=True)
    return start_ts, now, completed


def ding(tag: str, minutes: int, stop: threading.Event | None = None) -> None:
    """Play the ding; once `stop` is set (the user answered), skip what's left."""
    def stopped():
        return stop is not None and stop.is_set()

    try:
        for i in range(DING_REPEATS):
            if i:
                time.sleep(DING_GAP_S)
            if stopped():
                return
            subprocess.run(["afplay", "-v", str(VOLUME), SOUND_FILE], check=True)
    except (OSError, subprocess.CalledProcessError) as e:
        print(f"warning: afplay failed ({e}); using notification and bell", file=sys.stderr)
    if stopped():
        return
    text = f"{tag.capitalize()} session done — {minutes} min"
    text = text.replace("\\", "\\\\").replace('"', '\\"')
    try:
        subprocess.run(["osascript", "-e", f'display notification "{text}" with title "bonsai"'], check=False)
    except OSError as e:
        print(f"warning: notification failed ({e})", file=sys.stderr)
    sys.stdout.write("\a")
    sys.stdout.flush()


def start_ding(tag: str, minutes: int) -> threading.Event:
    """Ding in the background so the focus question can be answered right away."""
    stop = threading.Event()
    threading.Thread(target=ding, args=(tag, minutes, stop), daemon=True).start()
    return stop


def read_key() -> str:
    """One keypress, no Enter needed. '' on end of input."""
    if not stdin_is_tty():
        return sys.stdin.read(1)
    with single_keys():
        return os.read(sys.stdin.fileno(), 1).decode(errors="ignore")


def ask_focus() -> bool:
    """y or Enter = good, n = not focused. One key, other keys ignored. Ctrl+C counts as good."""
    print("Good focus session? [Y/n] ", end="", flush=True)
    try:
        while (key := read_key().lower()) not in ("y", "n", "\r", "\n", ""):
            pass
        good = key != "n"
    except KeyboardInterrupt:
        good = True
    print("y" if good else "n")
    return good


def start_caffeinate(pid: int) -> subprocess.Popen:
    return subprocess.Popen(["caffeinate", "-i", "-w", str(pid)])


def confirm(prompt: str) -> bool:
    try:
        return input(prompt + " ").strip().lower() in ("y", "yes")
    except (EOFError, KeyboardInterrupt):
        print()
        return False


# --- commands ---------------------------------------------------------------

def make_console() -> Console:
    return Console(highlight=False, emoji=False)


def needs_confirm(conn, tag: str) -> bool:
    return tag != "work" and tag not in get_tags(conn)


def new_tag_ok(conn, tag: str) -> bool:
    if needs_confirm(conn, tag) and not confirm(f'New tag "{tag}"? [y/N]'):
        print("Cancelled.")
        return False
    ensure_tag(conn, tag)
    return True


def cmd_start(conn, args) -> int:
    console = make_console()
    tag = resolve_tag(args.tag) if args.tag else get_setting(conn, "last_tag") or "work"
    minutes = args.minutes or int(get_setting(conn, "last_minutes") or DEFAULT_MINUTES)
    if not new_tag_ok(conn, tag):
        return 1
    set_setting(conn, "last_tag", tag)
    set_setting(conn, "last_minutes", str(minutes))

    if tag == "work":
        monday, sunday = week_bounds(date.today())
        warning = cap_warning(hours(fetch_sessions(conn, monday, sunday), "work"))
        if warning:
            console.print(escape(warning), style="yellow")

    emoji = emoji_for(tag, get_tags(conn))
    caffeinate = start_caffeinate(os.getpid())
    try:
        start_ts, end_ts, completed = run_timer(minutes, tag, emoji)
        actual = actual_minutes(start_ts, end_ts, minutes)
        row_id = add_session(conn, tag, datetime.fromtimestamp(start_ts).astimezone(),
                    datetime.fromtimestamp(end_ts).astimezone(), minutes, actual, completed, "timer")
        focused = True
        if completed:
            stop = start_ding(tag, minutes)
            focused = ask_focus()
            stop.set()
    finally:
        caffeinate.terminate()

    if completed and not focused:
        conn.execute("UPDATE sessions SET completed = 0 WHERE id = ?", (row_id,))
        conn.commit()
        console.print(f"{escape(tag)}: {actual:.0f} min logged, no plant this time.")
        return 0
    if completed:
        n = plants_for_session(actual, True)
        console.print(f"{emoji} {escape(tag)}: {actual:.0f} min done, {n} plant{'s' * (n != 1)} planted.")
    else:
        console.print(f"{escape(tag)}: stopped after {round(actual)} of {minutes} min. Nothing planted.")
    return 0


def cmd_log(conn, args) -> int:
    tag = resolve_tag(args.tag)
    day = args.date or date.today()
    start = datetime.combine(day, args.at).astimezone()
    end = start + timedelta(minutes=args.minutes)
    clash = overlapping(fetch_sessions(conn, day - timedelta(days=1), day), start, end)
    if clash:
        tags = get_tags(conn)
        listed = ", ".join(f"{emoji_for(s['tag'], tags)} {s['tag']} "
                           f"{datetime.fromisoformat(s['start']):%H:%M}–{datetime.fromisoformat(s['end']):%H:%M}"
                           for s in clash)
        if not confirm(f"Overlaps {listed}. Log anyway? [y/N]"):
            print("Cancelled.")
            return 1
    if not new_tag_ok(conn, tag):
        return 1
    add_session(conn, tag, start, end, args.minutes, float(args.minutes), True, "manual")
    emoji = emoji_for(tag, get_tags(conn))
    make_console().print(f"Logged {emoji} {escape(tag)}: {args.minutes} min on {start:%Y-%m-%d %H:%M}.")
    return 0


def cmd_today(conn, args) -> int:
    console = make_console()
    today = date.today()
    sessions = fetch_sessions(conn, today, today)
    tags = get_tags(conn)
    console.print(f"[bold]Today[/bold] {today:%a %Y-%m-%d}")
    if not sessions:
        console.print("No sessions today.")
        return 0
    for s in sessions:
        status = {"manual": "logged"}.get(s["source"], "done" if s["completed"] else session_status(s))
        console.print(f"  {s['start'][11:16]}–{s['end'][11:16]}  {emoji_for(s['tag'], tags)} {escape(s['tag'])}"
                      f"  {s['actual_min']:.0f} min  {status}  [dim]#{s['id']}[/]")
    console.print()
    for tag in dict.fromkeys(s["tag"] for s in sessions):
        h = hours(sessions, tag)
        color = WORK_COLOR if tag == "work" else LIFE_COLOR
        console.print(f"  {emoji_for(tag, tags)} {escape(tag)}  [{color}]{h * 60:.0f} min ({h:.1f}h)[/]")
    console.print(f"  [{WORK_COLOR}]work {hours(sessions, 'work'):.1f}h[/]"
                  f"  [{LIFE_COLOR}]life {hours(sessions, 'life'):.1f}h[/]")
    row = garden_row(day_plants([s for s in sessions if grows_plants(s)]), tags)
    console.print()
    console.print(f"  {row or 'nothing planted yet'}", soft_wrap=True)
    return 0


def cmd_work(conn, args) -> int:
    console = make_console()
    monday, sunday = week_bounds(date.today())
    if args.last:
        monday, sunday = monday - timedelta(days=7), sunday - timedelta(days=7)
    sessions = fetch_sessions(conn, monday, sunday)

    console.print(f"[bold]Week[/bold] {monday:%Y-%m-%d} – {monday + timedelta(days=4):%Y-%m-%d}")
    table = Table(box=box.SIMPLE_HEAD)
    table.add_column("Day")
    table.add_column("Work", justify="right", style=WORK_COLOR)
    for i in range(5):  # weekdays only; weekend work still counts in the total
        d = monday + timedelta(days=i)
        day = [s for s in sessions if session_date(s["start"]) == d]
        table.add_row(f"{d:%a %Y-%m-%d}", f"{hours(day, 'work'):.1f}")
    work_h = hours(sessions, "work")
    table.add_section()
    table.add_row("Total", f"{work_h:.1f}")
    console.print(table)

    filled = min(WORK_CAP_H, round(work_h))
    bar = "█" * filled + "░" * (WORK_CAP_H - filled)
    console.print(f"Work {work_h:.1f}h / {WORK_CAP_H}h  [{bar_color(work_h)}]{bar}[/]")
    return 0


def cmd_garden(conn, args) -> int:
    console = make_console()
    today = date.today()
    all_sessions = fetch_sessions(conn)
    done = [s for s in all_sessions if grows_plants(s)]
    dates = {session_date(s["start"]) for s in done}
    total_plants = sum(n for _, n in day_plants(done))
    tags = get_tags(conn)

    console.print(f"[bold]Garden[/bold]  streak {current_streak(dates, today)}"
                  f"  ·  best {best_streak(dates)}  ·  {total_plants} plants")
    legend = [f"{WORK_EMOJI} work"] + [f"{e} {escape(name)}" for name, e in tags.items()]
    console.print("  ".join(legend), soft_wrap=True)
    first, last = week_bounds(today)
    sessions = fetch_sessions(conn, first, last)
    table = Table(box=box.SIMPLE_HEAD)
    table.add_column("Day")
    table.add_column("Plants")
    for i in range(7):
        d = first + timedelta(days=i)
        day = [s for s in sessions if session_date(s["start"]) == d]
        row = garden_row(day_plants([s for s in day if grows_plants(s)]), tags)
        table.add_row(f"{d:%a %Y-%m-%d}", row)
    console.print(table)
    return 0


def cmd_tag(conn, args) -> int:
    console = make_console()
    tags = get_tags(conn)
    name = resolve_tag(args.name) if args.name else None
    if name and args.emoji:
        try:
            set_tag_emoji(conn, name, args.emoji)
        except ValueError as e:
            print(f"error: {e}", file=sys.stderr)
            return 1
        console.print(f"{args.emoji}  {escape(name)}  life")
        return 0
    rows = [("work", WORK_EMOJI, "work")] + [(n, e, "life") for n, e in tags.items()]
    if name:
        rows = [r for r in rows if r[0] == name]
        if not rows:
            print(f'error: no tag named "{name}"', file=sys.stderr)
            return 1
    for name, emoji, group in rows:
        console.print(f"{emoji}  {escape(name)}  {group}")
    return 0


def cmd_undo(conn, args) -> int:
    if args.id is not None:
        s = get_session(conn, args.id)
        if s is None:
            print(f"No session #{args.id}.")
            return 1
    else:
        s = last_session(conn)
        if s is None:
            print("No sessions to undo.")
            return 0
    status = "completed" if s["completed"] else session_status(s)
    print(f"#{s['id']}  {s['start'][:16].replace('T', ' ')}  {s['tag']}"
          f"  {s['actual_min']:.0f} of {s['planned_min']} min  {status}  ({s['source']})")
    if confirm("Delete this session? [y/N]"):
        delete_session(conn, s["id"])
        print("Deleted.")
    else:
        print("Kept.")
    return 0


def cmd_export(conn, args) -> int:
    target = Path(args.file) if args.file else Path.home() / f"bonsai-export-{date.today().isoformat()}.csv"
    rows = conn.execute(f"SELECT {', '.join(SESSION_COLS)} FROM sessions ORDER BY id").fetchall()
    with target.open("w", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(SESSION_COLS)
        writer.writerows(rows)
    print(f"Exported {len(rows)} sessions to {target}")
    return 0


def cmd_test_ding(conn, args) -> int:
    ding("work", DEFAULT_MINUTES)
    return 0


# --- CLI --------------------------------------------------------------------

def minutes_arg(s: str) -> int:
    if not (s.isascii() and s.isdigit()) or int(s) < 1:
        raise argparse.ArgumentTypeError(f"minutes must be a whole number >= 1, got {s!r}")
    return int(s)


def at_arg(s: str) -> dtime:
    try:
        return datetime.strptime(s, "%H:%M").time()
    except ValueError:
        raise argparse.ArgumentTypeError(f"expected HH:MM, got {s!r}") from None


def log_span(minutes: int | None, start: dtime | None, end: dtime | None) -> tuple[int, dtime]:
    """Minutes and start time for `log`, from either minutes or --start/--end."""
    if end is None:
        if minutes is None:
            raise ValueError("give minutes, or --start and --end")
        return minutes, start or dtime(12, 0)
    if minutes is not None:
        raise ValueError("give minutes or --end, not both")
    if start is None:
        raise ValueError("--end needs --start")
    span = (end.hour * 60 + end.minute) - (start.hour * 60 + start.minute)
    if span < 1:
        raise ValueError("--end must be after --start")
    return span, start


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="bonsai", description="Pomodoro + time tracker with a garden.")
    sub = parser.add_subparsers(dest="cmd")

    p = sub.add_parser("start", help="start a session (default command)")
    p.add_argument("tag", nargs="?", help="tag (w = work) or minutes")
    p.add_argument("minutes", nargs="?", type=minutes_arg)

    sub.add_parser("today", help="today's sessions and garden row")

    p = sub.add_parser("work", help="work hours per day this week vs the 40h cap")
    p.add_argument("--last", action="store_true", help="previous Mon–Sun week")

    sub.add_parser("garden", help="last 4 weeks as a garden")

    p = sub.add_parser("log", help="add a session you forgot to track")
    p.add_argument("tag")
    p.add_argument("minutes", nargs="?", type=minutes_arg, help="omit if you give --start and --end")
    p.add_argument("--date", type=date.fromisoformat, help="YYYY-MM-DD (default today)")
    p.add_argument("--at", "--start", dest="at", type=at_arg, help="HH:MM start time (default 12:00)")
    p.add_argument("--end", type=at_arg, help="HH:MM end time; minutes are worked out for you")

    p = sub.add_parser("tag", help="list tags or set a life tag's emoji")
    p.add_argument("name", nargs="?")
    p.add_argument("emoji", nargs="?")

    p = sub.add_parser("undo", help="delete the most recent session, or one by #id from `today`")
    p.add_argument("id", nargs="?", type=int)

    p = sub.add_parser("export", help="CSV of all sessions")
    p.add_argument("file", nargs="?")

    sub.add_parser("test-ding", help="play the end-of-session ding now")
    return parser


COMMANDS = {
    "start": cmd_start, "today": cmd_today, "work": cmd_work, "garden": cmd_garden,
    "log": cmd_log, "tag": cmd_tag, "undo": cmd_undo, "export": cmd_export,
    "test-ding": cmd_test_ding,
}


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.cmd is None:
        args = parser.parse_args(["start"])
    if args.cmd == "start" and args.tag and args.tag.isascii() and args.tag.isdigit():
        if args.minutes is not None:
            parser.error("give minutes once: bonsai start [tag] [minutes]")
        try:
            args.minutes = minutes_arg(args.tag)
        except argparse.ArgumentTypeError as e:
            parser.error(str(e))
        args.tag = None
    if args.cmd == "log":
        try:
            args.minutes, args.at = log_span(args.minutes, args.at, args.end)
        except ValueError as e:
            parser.error(str(e))
    conn = init_db(db_path())
    try:
        return COMMANDS[args.cmd](conn, args)
    finally:
        conn.close()


if __name__ == "__main__":
    sys.exit(main())
