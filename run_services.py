import hashlib
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).parent
load_dotenv(ROOT / ".env")
# Render injects PORT, so the hosted service runs API only. Local runs keep the
# bot and API together so both use the same SQLite database.
PORT = os.getenv("PORT")
processes = []
lock_handle = None


def acquire_bot_lock() -> None:
    global lock_handle
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    if not token:
        raise RuntimeError("Укажи TELEGRAM_BOT_TOKEN в .env перед запуском.")
    digest = hashlib.sha256(token.encode()).hexdigest()[:24]
    path = Path(tempfile.gettempdir()) / f"shel-bot-{digest}.lock"
    lock_handle = path.open("a+b")
    if os.name == "nt":
        import msvcrt
        lock_handle.seek(0)
        if path.stat().st_size == 0:
            lock_handle.write(b"0")
            lock_handle.flush()
        try:
            msvcrt.locking(lock_handle.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError as exc:
            lock_handle.close()
            lock_handle = None
            raise RuntimeError("Этот SHEL бот уже запущен на компьютере.") from exc
    else:
        import fcntl
        try:
            fcntl.flock(lock_handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            lock_handle.close()
            lock_handle = None
            raise RuntimeError("Этот SHEL бот уже запущен на компьютере.") from exc


def stop_all() -> None:
    for process in processes:
        if process.poll() is None:
            process.terminate()
    for process in processes:
        if process.poll() is None:
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()


def main() -> int:
    if not PORT:
        acquire_bot_lock()
        processes.append(subprocess.Popen(
            [sys.executable, "-u", str(ROOT / "help_bot_shel.py")], cwd=ROOT
        ))
    api_port = PORT or "8000"
    processes.append(subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "web_api:app", "--host", "0.0.0.0", "--port", api_port],
        cwd=ROOT,
    ))
    try:
        while all(process.poll() is None for process in processes):
            time.sleep(1)
        return next((process.returncode for process in processes if process.returncode not in (None, 0)), 0)
    finally:
        stop_all()


if __name__ == "__main__":
    raise SystemExit(main())
