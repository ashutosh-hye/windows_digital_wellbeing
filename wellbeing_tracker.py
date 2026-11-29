import asyncio
import ctypes
from ctypes import Structure, byref, c_uint, sizeof
from datetime import datetime, timedelta
import os
import shutil
import sqlite3
import sys
import tempfile
import threading
import time

from flask import Flask, jsonify, render_template, request
from PIL import Image, ImageDraw
import psutil
import pystray
import webview

try:
    import win32con
    import win32gui
    import win32ts
    HAS_WIN32 = True
except ImportError:
    HAS_WIN32 = False

DATA_DIR = os.path.join(os.path.expanduser("~"), "DigitalWellbeingData")
os.makedirs(DATA_DIR, exist_ok=True)
DB_PATH = os.path.join(DATA_DIR, "wellbeing.db")

IDLE_THRESHOLD_SECONDS = 60
POLL_INTERVAL_SECONDS = 2
PORT = 5050

db_lock = threading.Lock()
notif_status = "Initializing..."
main_window = None
alerted_limits_today: set[str] = set()


def resource_path(relative_path: str) -> str:
    base_path = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(base_path, relative_path)


def init_db() -> None:
    with db_lock:
        conn = sqlite3.connect(DB_PATH)
        cur = conn.cursor()
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS app_usage (
                date TEXT NOT NULL,
                app_name TEXT NOT NULL,
                seconds INTEGER NOT NULL DEFAULT 0,
                opens INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (date, app_name)
            )
            """
        )
        # Ensure 'opens' column exists for users upgrading from v1
        cur.execute("PRAGMA table_info(app_usage)")
        cols = [r[1] for r in cur.fetchall()]
        if "opens" not in cols:
            cur.execute("ALTER TABLE app_usage ADD COLUMN opens INTEGER NOT NULL DEFAULT 0")

        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS daily_stats (
                date TEXT PRIMARY KEY,
                unlocks INTEGER NOT NULL DEFAULT 0,
                notifications INTEGER NOT NULL DEFAULT 0
            )
            """
        )
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS notification_apps (
                date TEXT NOT NULL,
                app_name TEXT NOT NULL,
                count INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (date, app_name)
            )
            """
        )
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS app_limits (
                app_name TEXT PRIMARY KEY,
                limit_minutes INTEGER NOT NULL DEFAULT 0
            )
            """
        )
        conn.commit()
        conn.close()


def today_str() -> str:
    return datetime.now().strftime("%Y-%m-%d")


def record_app_tick(app_name: str, seconds: int, is_new_open: bool) -> None:
    d = today_str()
    open_inc = 1 if is_new_open else 0
    limit_hit_msg = None

    with db_lock:
        conn = sqlite3.connect(DB_PATH)
        cur = conn.cursor()
        cur.execute(
            """
            INSERT INTO app_usage (date, app_name, seconds, opens)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(date, app_name) DO UPDATE SET
                seconds = seconds + excluded.seconds,
                opens = opens + excluded.opens
            """,
            (d, app_name, seconds, open_inc),
        )
        cur.execute(
            "SELECT u.seconds, l.limit_minutes FROM app_usage u "
            "LEFT JOIN app_limits l ON u.app_name = l.app_name "
            "WHERE u.date = ? AND u.app_name = ?",
            (d, app_name),
        )
        row = cur.fetchone()
        conn.commit()
        conn.close()

    if row and row[1] and row[1] > 0:
        used_min = row[0] / 60.0
        key = f"{d}:{app_name}"
        if used_min >= row[1] and key not in alerted_limits_today:
            alerted_limits_today.add(key)
            limit_hit_msg = f"{app_name} ka aaj ka {row[1]} min limit poora ho gaya hai!"

    if limit_hit_msg and os.name == "nt":
        threading.Thread(
            target=lambda: ctypes.windll.user32.MessageBoxW(
                0, limit_hit_msg, "Digital Wellbeing — App Timer", 0x40 | 0x1000
            ),
            daemon=True,
        ).start()


def increment_unlock() -> None:
    d = today_str()
    with db_lock:
        conn = sqlite3.connect(DB_PATH)
        cur = conn.cursor()
        cur.execute(
            """
            INSERT INTO daily_stats (date, unlocks, notifications)
            VALUES (?, 1, 0)
            ON CONFLICT(date) DO UPDATE SET unlocks = unlocks + 1
            """,
            (d,),
        )
        conn.commit()
        conn.close()


def increment_notification(app_name: str, count: int = 1) -> None:
    d = today_str()
    with db_lock:
        conn = sqlite3.connect(DB_PATH)
        cur = conn.cursor()
        cur.execute(
            """
            INSERT INTO daily_stats (date, unlocks, notifications)
            VALUES (?, 0, ?)
            ON CONFLICT(date) DO UPDATE SET notifications = notifications + excluded.notifications
            """,
            (d, count),
        )
        cur.execute(
            """
            INSERT INTO notification_apps (date, app_name, count)
            VALUES (?, ?, ?)
            ON CONFLICT(date, app_name) DO UPDATE SET count = count + excluded.count
            """,
            (d, app_name, count),
        )
        conn.commit()
        conn.close()


class LASTINPUTINFO(Structure):
    _fields_ = [("cbSize", c_uint), ("dwTime", c_uint)]


def get_idle_seconds() -> float:
    if os.name != "nt":
        return 0.0
    lii = LASTINPUTINFO()
    lii.cbSize = sizeof(LASTINPUTINFO)
    if ctypes.windll.user32.GetLastInputInfo(byref(lii)):
        millis = ctypes.windll.kernel32.GetTickCount() - lii.dwTime
        return max(0.0, millis / 1000.0)
    return 0.0


def get_active_app_name() -> str | None:
    if os.name != "nt":
        return None
    try:
        hwnd = ctypes.windll.user32.GetForegroundWindow()
        if not hwnd:
            return None
        pid = ctypes.c_ulong()
        ctypes.windll.user32.GetWindowThreadProcessId(hwnd, byref(pid))
        if pid.value == 0:
            return None
        proc = psutil.Process(pid.value)
        name = proc.name()
        if name.lower() in ("lockapp.exe", "logonui.exe", "digitalwellbeing.exe"):
            return None
        return name.replace(".exe", "").replace(".EXE", "")
    except Exception:
        return None


def app_usage_loop(stop_event: threading.Event) -> None:
    last_app = None
    while not stop_event.is_set():
        if get_idle_seconds() < IDLE_THRESHOLD_SECONDS:
            app_name = get_active_app_name()
            if app_name:
                is_new_open = app_name != last_app
                record_app_tick(app_name, POLL_INTERVAL_SECONDS, is_new_open)
                last_app = app_name
        else:
            last_app = None
        stop_event.wait(POLL_INTERVAL_SECONDS)


def unlock_listener_loop(stop_event: threading.Event) -> None:
    if not HAS_WIN32 or os.name != "nt":
        return

    WM_WTSSESSION_CHANGE = 0x02B1
    WTS_SESSION_UNLOCK = 0x8

    def wnd_proc(hwnd, msg, wparam, lparam):
        if msg == WM_WTSSESSION_CHANGE and wparam == WTS_SESSION_UNLOCK:
            increment_unlock()
        elif msg == win32con.WM_DESTROY:
            win32gui.PostQuitMessage(0)
        return win32gui.DefWindowProc(hwnd, msg, wparam, lparam)

    try:
        wc = win32gui.WNDCLASS()
        wc.lpfnWndProc = wnd_proc
        wc.lpszClassName = "DigitalWellbeingUnlockListener"
        wc.hInstance = win32gui.GetModuleHandle(None)
        class_atom = win32gui.RegisterClass(wc)
        hwnd = win32gui.CreateWindow(
            class_atom, "UnlockListener", 0, 0, 0, 0, 0, 0, 0, wc.hInstance, None
        )
        win32ts.WTSRegisterSessionNotification(hwnd, win32ts.NOTIFY_FOR_THIS_SESSION)

        while not stop_event.is_set():
            win32gui.PumpWaitingMessages()
            time.sleep(0.5)

        win32ts.WTSUnRegisterSessionNotification(hwnd)
        win32gui.DestroyWindow(hwnd)
    except Exception:
        pass


def wpndatabase_fallback_loop(stop_event: threading.Event) -> None:
    """Fallback: read Windows local wpndatabase.db safely via temp copy."""
    global notif_status
    wpn_path = os.path.join(
        os.environ.get("LOCALAPPDATA", ""),
        "Microsoft",
        "Windows",
        "Notifications",
        "wpndatabase.db",
    )
    if not os.path.exists(wpn_path):
        notif_status = "Windows Notification DB unavailable"
        return

    notif_status = "Active (Local DB)"
    seen_ids: set[int] = set()
    first_run = True

    while not stop_event.is_set():
        tmp_dir = tempfile.mkdtemp(prefix="wpn_copy_")
        try:
            tmp_db = os.path.join(tmp_dir, "wpndatabase.db")
            shutil.copy2(wpn_path, tmp_db)
            conn = sqlite3.connect(tmp_db)
            cur = conn.cursor()
            cur.execute(
                """
                SELECT n.Id, COALESCE(h.PrimaryId, 'System')
                FROM Notification n
                LEFT JOIN NotificationHandler h ON n.HandlerId = h.RecordId
                """
            )
            rows = cur.fetchall()
            conn.close()

            for nid, handler_id in rows:
                if nid not in seen_ids:
                    seen_ids.add(nid)
                    if not first_run:
                        clean_name = str(handler_id).split("!")[0].split("\\")[-1].replace(".exe", "")
                        increment_notification(clean_name or "System", 1)
            first_run = False
        except Exception:
            pass
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)
        stop_event.wait(5)


async def _notification_async_worker(stop_event: threading.Event) -> bool:
    global notif_status
    try:
        from winsdk.windows.ui.notifications.management import (
            UserNotificationListener,
            UserNotificationListenerAccessStatus,
        )
        from winsdk.windows.ui.notifications import NotificationKinds

        listener = UserNotificationListener.get_current()
        if listener is None:
            return False
        status = await listener.request_access_async()
        if status != UserNotificationListenerAccessStatus.ALLOWED:
            return False

        notif_status = "Active (WinRT)"
        seen_ids: set[int] = set()
        existing = await listener.get_notifications_async(NotificationKinds.TOAST)
        for n in existing:
            seen_ids.add(n.id)

        while not stop_event.is_set():
            try:
                current = await listener.get_notifications_async(NotificationKinds.TOAST)
                for n in current:
                    if n.id not in seen_ids:
                        seen_ids.add(n.id)
                        app_name = "System"
                        try:
                            if n.app_info and n.app_info.display_info:
                                app_name = n.app_info.display_info.display_name or "System"
                        except Exception:
                            pass
                        increment_notification(app_name, 1)
            except Exception:
                pass
            await asyncio.sleep(3)
        return True
    except Exception:
        return False


def notification_listener_loop(stop_event: threading.Event) -> None:
    if os.name != "nt":
        return
    ok = False
    try:
        ok = asyncio.run(_notification_async_worker(stop_event))
    except Exception:
        ok = False
    if not ok and not stop_event.is_set():
        wpndatabase_fallback_loop(stop_event)


app = Flask(__name__, template_folder=resource_path("templates"))


@app.route("/")
def index():
    return render_template("index.html")


@app.route("/api/stats")
def api_stats():
    target_date = request.args.get("date") or today_str()
    with db_lock:
        conn = sqlite3.connect(DB_PATH)
        cur = conn.cursor()

        cur.execute(
            """
            SELECT u.app_name, u.seconds, u.opens, COALESCE(l.limit_minutes, 0)
            FROM app_usage u
            LEFT JOIN app_limits l ON u.app_name = l.app_name
            WHERE u.date = ?
            ORDER BY u.seconds DESC
            """,
            (target_date,),
        )
        apps_raw = cur.fetchall()

        cur.execute(
            "SELECT app_name, count FROM notification_apps WHERE date = ? ORDER BY count DESC",
            (target_date,),
        )
        notif_map = {r[0].lower(): r[1] for r in cur.fetchall()}

        apps = []
        total_seconds = 0
        total_opens = 0
        for name, sec, opens, limit_min in apps_raw:
            total_seconds += sec
            total_opens += opens
            apps.append(
                {
                    "name": name,
                    "seconds": sec,
                    "opens": opens,
                    "limit_minutes": limit_min,
                    "notifications": notif_map.get(name.lower(), 0),
                }
            )

        cur.execute(
            "SELECT unlocks, notifications FROM daily_stats WHERE date = ?",
            (target_date,),
        )
        row = cur.fetchone()
        unlocks = row[0] if row else 0
        notifications = row[1] if row else 0

        base_dt = datetime.strptime(target_date, "%Y-%m-%d")
        weekly = []
        for i in range(6, -1, -1):
            d_str = (base_dt - timedelta(days=i)).strftime("%Y-%m-%d")
            cur.execute(
                "SELECT COALESCE(SUM(seconds), 0) FROM app_usage WHERE date = ?",
                (d_str,),
            )
            sec = cur.fetchone()[0]
            weekly.append(
                {
                    "date": d_str,
                    "label": (base_dt - timedelta(days=i)).strftime("%a"),
                    "seconds": sec,
                }
            )
        conn.close()

    return jsonify(
        {
            "date": target_date,
            "total_seconds": total_seconds,
            "total_opens": total_opens,
            "unlocks": unlocks,
            "notifications": notifications,
            "notification_status": notif_status,
            "apps": apps,
            "weekly": weekly,
            "db_path": DB_PATH,
        }
    )


@app.route("/api/app/<app_name>")
def api_app_detail(app_name: str):
    target_date = request.args.get("date") or today_str()
    with db_lock:
        conn = sqlite3.connect(DB_PATH)
        cur = conn.cursor()

        cur.execute(
            "SELECT seconds, opens FROM app_usage WHERE date = ? AND app_name = ?",
            (target_date, app_name),
        )
        row = cur.fetchone()
        seconds, opens = (row[0], row[1]) if row else (0, 0)

        cur.execute(
            "SELECT limit_minutes FROM app_limits WHERE app_name = ?",
            (app_name,),
        )
        lrow = cur.fetchone()
        limit_minutes = lrow[0] if lrow else 0

        cur.execute(
            "SELECT COALESCE(SUM(count), 0) FROM notification_apps WHERE date = ? AND LOWER(app_name) = LOWER(?)",
            (target_date, app_name),
        )
        notif_count = cur.fetchone()[0]

        base_dt = datetime.strptime(target_date, "%Y-%m-%d")
        weekly = []
        for i in range(6, -1, -1):
            d_str = (base_dt - timedelta(days=i)).strftime("%Y-%m-%d")
            cur.execute(
                "SELECT COALESCE(seconds, 0), COALESCE(opens, 0) FROM app_usage WHERE date = ? AND app_name = ?",
                (d_str, app_name),
            )
            r = cur.fetchone()
            weekly.append(
                {
                    "date": d_str,
                    "label": (base_dt - timedelta(days=i)).strftime("%a"),
                    "seconds": r[0] if r else 0,
                    "opens": r[1] if r else 0,
                }
            )
        conn.close()

    return jsonify(
        {
            "app_name": app_name,
            "date": target_date,
            "seconds": seconds,
            "opens": opens,
            "notifications": notif_count,
            "limit_minutes": limit_minutes,
            "weekly": weekly,
        }
    )


@app.route("/api/limit", methods=["POST"])
def api_set_limit():
    data = request.get_json(force=True)
    app_name = data.get("app_name")
    limit_minutes = int(data.get("limit_minutes", 0))
    if not app_name:
        return jsonify({"ok": False}), 400
    with db_lock:
        conn = sqlite3.connect(DB_PATH)
        cur = conn.cursor()
        cur.execute(
            """
            INSERT INTO app_limits (app_name, limit_minutes)
            VALUES (?, ?)
            ON CONFLICT(app_name) DO UPDATE SET limit_minutes = excluded.limit_minutes
            """,
            (app_name, max(0, limit_minutes)),
        )
        conn.commit()
        conn.close()
    return jsonify({"ok": True, "app_name": app_name, "limit_minutes": max(0, limit_minutes)})


def create_tray_icon_image() -> Image.Image:
    img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    draw.ellipse((4, 4, 60, 60), fill=(49, 134, 255, 255))
    draw.arc((14, 14, 50, 50), start=30, end=310, fill=(255, 255, 255, 255), width=6)
    return img


def run_flask() -> None:
    app.run(host="127.0.0.1", port=PORT, debug=False, use_reloader=False)


def main() -> None:
    global main_window
    init_db()
    stop_event = threading.Event()

    threads = [
        threading.Thread(target=app_usage_loop, args=(stop_event,), daemon=True),
        threading.Thread(target=unlock_listener_loop, args=(stop_event,), daemon=True),
        threading.Thread(target=notification_listener_loop, args=(stop_event,), daemon=True),
        threading.Thread(target=run_flask, daemon=True),
    ]
    for t in threads:
        t.start()

    time.sleep(0.8)

    main_window = webview.create_window(
        "Digital Wellbeing — Offline",
        f"http://127.0.0.1:{PORT}",
        width=980,
        height=720,
        min_size=(760, 560),
    )

    def on_closing():
        # Hide window instead of quitting so background tracking continues
        main_window.hide()
        return False

    main_window.events.closing += on_closing

    def show_window(icon=None, item=None):
        if main_window:
            main_window.show()

    def quit_app(icon, item):
        stop_event.set()
        icon.stop()
        if main_window:
            main_window.destroy()

    menu = pystray.Menu(
        pystray.MenuItem("Open Digital Wellbeing", show_window, default=True),
        pystray.MenuItem("Quit Completely", quit_app),
    )
    tray_icon = pystray.Icon(
        "DigitalWellbeing",
        create_tray_icon_image(),
        "Digital Wellbeing (Offline)",
        menu,
    )
    threading.Thread(target=tray_icon.run, daemon=True).start()

    webview.start()


if __name__ == "__main__":
    main()
