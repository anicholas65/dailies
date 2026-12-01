"""Background scheduler (indexing + retention) and the download queue worker."""
import contextlib
import datetime as dt
import fcntl
import threading
import time

from . import config, db, ytdl

_stop = threading.Event()
_wake = threading.Event()
_index_lock = threading.Lock()
_download_lock = threading.Lock()  # one download at a time inside this process
_started = False
state = {"indexing": None, "paused": False, "pause_reason": ""}


def due_sources():
    now = dt.datetime.utcnow()
    for s in db.q("SELECT * FROM sources WHERE enabled=1"):
        if not s["last_indexed"]:
            yield s
            continue
        last = dt.datetime.fromisoformat(s["last_indexed"])
        if now - last >= dt.timedelta(hours=s["interval_hours"]):
            yield s


def index_now(source_id: int):
    """Index one source in a background thread (used by the UI buttons)."""
    def go():
        with _index_lock:
            state["indexing"] = source_id
            try:
                ytdl.index_source(source_id)
            finally:
                state["indexing"] = None
        _wake.set()
    threading.Thread(target=go, daemon=True).start()


def scheduler_loop():
    last_retention = 0.0
    while not _stop.is_set():
        if db.setting("scheduler") == "1":
            for s in list(due_sources()):
                if _stop.is_set():
                    break
                with _index_lock:
                    state["indexing"] = s["id"]
                    try:
                        ytdl.index_source(s["id"])
                    finally:
                        state["indexing"] = None
                _wake.set()
            if time.time() - last_retention > 3600:
                ytdl.apply_retention()
                last_retention = time.time()
        _stop.wait(60)


@contextlib.contextmanager
def one_download():
    """Hold the download slot: a thread lock plus a file lock in the config folder, so a second
    downloader (a doubled start, or another container on the same appdata) waits for the current
    download to finish instead of starting alongside it."""
    with _download_lock:
        config.CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        with open(config.CONFIG_DIR / ".download.lock", "w") as fh:
            while True:
                try:
                    fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if _stop.wait(2):
                        raise InterruptedError("stopping")
            try:
                yield
            finally:
                fcntl.flock(fh, fcntl.LOCK_UN)


def busy() -> bool:
    """A download is still running (here or in another downloader)."""
    return bool(ytdl.progress) or db.one("SELECT 1 FROM media WHERE status='downloading' LIMIT 1") is not None


def next_job():
    """The next queued download (or library refresh), or (None, None)."""
    if state["paused"]:
        return None, None
    row = db.one(
        "SELECT m.id FROM media m JOIN sources s ON s.id=m.source_id "
        "WHERE m.status='queued' ORDER BY m.priority DESC, m.upload_date IS NULL, m.upload_date DESC, m.id LIMIT 1")
    if row is not None:
        return row["id"], ytdl.download
    row = db.one("SELECT id FROM media WHERE refresh=1 AND status='downloaded' ORDER BY id LIMIT 1")
    return (row["id"], ytdl.refresh) if row is not None else (None, None)


def download_loop():
    while not _stop.is_set():
        result = None
        try:
            # Take the download slot first, then pick the next item: a queued video only starts once
            # the current download has completely finished.
            with one_download():
                if not busy():
                    mid, job = next_job()
                    if mid is not None:
                        result = job(mid)
        except InterruptedError:
            break
        if result is None:
            _wake.wait(30 if not busy() else 5)
            _wake.clear()
            continue
        if result == "login":
            # YouTube's bot check fails every request the same way - stop hammering it.
            set_paused(True, "YouTube wants you signed in (bot check). Sign in, then resume.")
            db.log("warn", "Queue paused: " + state["pause_reason"])
            continue
        try:
            pause = float(db.setting("sleep_seconds") or 0)
        except ValueError:
            pause = 0
        _stop.wait(pause)


def set_paused(paused: bool, reason: str = ""):
    """Stop/resume the queue. Remembered across restarts (the reason isn't)."""
    state.update(paused=paused, pause_reason=reason if paused else "")
    db.run("INSERT OR REPLACE INTO settings(key, value) VALUES ('queue_paused', ?)", ("1" if paused else "0",))
    _wake.set()


def stop_downloads():
    """Stop the queue now: the running download is cancelled and goes back to the front of the queue."""
    set_paused(True)
    for mid in list(ytdl.progress):
        ytdl.cancel[mid] = "queued"


def start():
    global _started
    if _started:  # never run two download loops
        return
    _started = True
    state["paused"] = db.setting("queue_paused") == "1"
    threading.Thread(target=scheduler_loop, name="scheduler", daemon=True).start()
    threading.Thread(target=download_loop, name="downloader", daemon=True).start()


def stop():
    _stop.set()
    _wake.set()


def kick():
    _wake.set()
