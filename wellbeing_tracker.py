import asyncio
import ctypes
from ctypes import Structure, byref, c_uint, sizeof
from datetime import datetime, timedelta
import os
import sqlite3
import sys
import threading
import time
import webbrowser

from flask import Flask, jsonify, render_template, request
from PIL import Image, ImageDraw
import psutil
import pystray

try:
    import win32con
    import win32gui
    import win32ts
    HAS_WIN32 = True
except ImportError:
    HAS_WIN32 = False

# Store database in user home folder so it is always writable & 100% offline
DATA_DIR = os.path.join(os.path.expanduser("~"), "DigitalWellbeingData")
os.makedirs(DATA_DIR, exist_ok=True)
DB_PATH = os.path.join(DATA_DIR, "wellbeing.db")

IDLE_THRESHOLD_SECONDS = 60
POLL_INTERVAL_SECONDS = 2
PORT = 5050

db_lock = threading.Lock()
notif_status = "Initializing..."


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
                PRIMARY KEY (date, app_name)
            )
            """
        )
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
        conn.commit()
        conn.close()


def today_str() -> str:
    return datetime.now().strftime("%Y-%m-%d")


def add_app_usage(app_name: str, seconds: int) -> None:
    d = today_str()
    with db_lock:
        conn = sqlite3.connect(DB_PATH)
        cur = conn.cursor()
        cur.execute(
            """
            INSERT INTO app_usage (date, app_name, seconds)
            VALUES (?, ?, ?)
            ON CONFLICT(date, app_name) DO UPDATE SET seconds = seconds + excluded.seconds
            """,
            (d, app_name, seconds),
        )
        conn.commit()
        conn.close()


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


def increment_notification(app_name: str) -> None:
    d = today_str()
    with db_lock:
        conn = sqlite3.connect(DB_PATH)
        cur = conn.cursor()
        cur.execute(
            """
            INSERT INTO daily_stats (date, unlocks, notifications)
            VALUES (?, 0, 1)
            ON CONFLICT(date) DO UPDATE SET notifications = notifications + 1
            """,
            (d,),
        )
        cur.execute(
            """
            INSERT INTO notification_apps (date, app_name, count)
            VALUES (?, ?, 1)
            ON CONFLICT(date, app_name) DO UPDATE SET count = count + 1
            """,
            (d, app_name),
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
        if name.lower() in ("lockapp.exe", "logonui.exe"):
            return None
        return name.replace(".exe", "").replace(".EXE", "")
    except Exception:
        return None


def app_usage_loop(stop_event: threading.Event) -> None:
    while not stop_event.is_set():
        if get_idle_seconds() < IDLE_THRESHOLD_SECONDS:
            app_name = get_active_app_name()
            if app_name:
                add_app_usage(app_name, POLL_INTERVAL_SECONDS)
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


async def _notification_async_worker(stop_event: threading.Event) -> None:
    global notif_status
    try:
        from winsdk.windows.ui.notifications.management import (
            UserNotificationListener,
            UserNotificationListenerAccessStatus,
        )
        from winsdk.windows.ui.notifications import NotificationKinds
    except Exception:
        notif_status = "Unavailable (winsdk not installed)"
        return

    try:
        listener = UserNotificationListener.get_current()
        status = await listener.request_access_async()
        if status != UserNotificationListenerAccessStatus.ALLOWED:
            notif_status = "Permission denied by Windows (app usage & unlocks still active)"
            return

        notif_status = "Active"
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
                        increment_notification(app_name)
            except Exception:
                pass
            await asyncio.sleep(3)
    except Exception as exc:
        notif_status = f"Limited ({type(exc).__name__})"


def notification_listener_loop(stop_event: threading.Event) -> None:
    if os.name != "nt":
        return
    try:
        asyncio.run(_notification_async_worker(stop_event))
    except Exception:
        pass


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
            "SELECT app_name, seconds FROM app_usage WHERE date = ? ORDER BY seconds DESC",
            (target_date,),
        )
        apps = [{"name": row[0], "seconds": row[1]} for row in cur.fetchall()]
        total_seconds = sum(a["seconds"] for a in apps)

        cur.execute(
            "SELECT unlocks, notifications FROM daily_stats WHERE date = ?",
            (target_date,),
        )
        row = cur.fetchone()
        unlocks = row[0] if row else 0
        notifications = row[1] if row else 0

        cur.execute(
            "SELECT app_name, count FROM notification_apps WHERE date = ? ORDER BY count DESC",
            (target_date,),
        )
        notif_apps = [{"name": r[0], "count": r[1]} for r in cur.fetchall()]

        # Last 7 days trend
        base_dt = datetime.strptime(target_date, "%Y-%m-%d")
        weekly = []
        for i in range(6, -1, -1):
            d_str = (base_dt - timedelta(days=i)).strftime("%Y-%m-%d")
            cur.execute(
                "SELECT COALESCE(SUM(seconds), 0) FROM app_usage WHERE date = ?",
                (d_str,),
            )
            sec = cur.fetchone()[0]
            weekly.append({"date": d_str, "label": (base_dt - timedelta(days=i)).strftime("%a"), "seconds": sec})

        conn.close()

    return jsonify(
        {
            "date": target_date,
            "total_seconds": total_seconds,
            "unlocks": unlocks,
            "notifications": notifications,
            "notification_status": notif_status,
            "apps": apps,
            "notif_apps": notif_apps,
            "weekly": weekly,
            "db_path": DB_PATH,
        }
    )


def create_tray_icon_image() -> Image.Image:
    img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    draw.ellipse((4, 4, 60, 60), fill=(49, 134, 255, 255))
    draw.arc((14, 14, 50, 50), start=30, end=310, fill=(255, 255, 255, 255), width=6)
    return img


def run_flask() -> None:
    app.run(host="127.0.0.1", port=PORT, debug=False, use_reloader=False)


def main() -> None:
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

    def open_dashboard(icon=None, item=None):
        webbrowser.open(f"http://127.0.0.1:{PORT}")

    def quit_app(icon, item):
        stop_event.set()
        icon.stop()

    menu = pystray.Menu(
        pystray.MenuItem("Open Digital Wellbeing", open_dashboard, default=True),
        pystray.MenuItem("Quit", quit_app),
    )
    icon = pystray.Icon("DigitalWellbeing", create_tray_icon_image(), "Digital Wellbeing (Offline)", menu)
    icon.run()


if __name__ == "__main__":
    main()
