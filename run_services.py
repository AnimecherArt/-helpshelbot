import os
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).parent
PORT = os.getenv("PORT", "8000")
processes = []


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
    bot = subprocess.Popen([sys.executable, "-u", str(ROOT / "help_bot_shel.py")], cwd=ROOT)
    processes.append(bot)
    api = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "web_api:app", "--host", "0.0.0.0", "--port", PORT],
        cwd=ROOT,
    )
    processes.append(api)
    try:
        while all(process.poll() is None for process in processes):
            time.sleep(1)
        return next((process.returncode for process in processes if process.returncode not in (None, 0)), 0)
    finally:
        stop_all()


if __name__ == "__main__":
    raise SystemExit(main())
