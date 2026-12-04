"""Tests for fcntl-based cross-thread and cross-process RunLock (S7.1, AC20)."""

from __future__ import annotations

import subprocess
import sys
import threading
from pathlib import Path

import pytest

from shop_scraper.pipeline.lock import RunLock, RunLockBusy


def test_run_lock_acquire_release_and_reacquire(tmp_path: Path) -> None:
    lock_path = tmp_path / "nested" / "run.lock"
    lock = RunLock(lock_path)

    assert not lock.locked
    with lock:
        assert lock.locked
        assert lock_path.is_file()
    assert not lock.locked

    # Can be acquired again after clean release.
    with RunLock(lock_path) as second:
        assert second.locked


def test_run_lock_releases_after_exception(tmp_path: Path) -> None:
    lock_path = tmp_path / "run.lock"

    with pytest.raises(RuntimeError, match="boom"), RunLock(lock_path):
        raise RuntimeError("boom")

    with RunLock(lock_path) as recovered:
        assert recovered.locked


def test_run_lock_rejects_reentrant_acquire_on_same_instance(tmp_path: Path) -> None:
    lock = RunLock(tmp_path / "run.lock")
    with lock, pytest.raises(RunLockBusy):
        lock.acquire()


def test_run_lock_busy_across_threads(tmp_path: Path) -> None:
    lock_path = tmp_path / "run.lock"
    acquired = threading.Event()
    release = threading.Event()
    holder_errors: list[BaseException] = []

    def holder() -> None:
        try:
            with RunLock(lock_path):
                acquired.set()
                release.wait(timeout=5.0)
        except BaseException as exc:  # pragma: no cover - defensive
            holder_errors.append(exc)
            acquired.set()

    thread = threading.Thread(target=holder, daemon=True)
    thread.start()
    try:
        assert acquired.wait(timeout=5.0)
        assert not holder_errors

        with pytest.raises(RunLockBusy), RunLock(lock_path):
            pass  # pragma: no cover
    finally:
        release.set()
        thread.join(timeout=5.0)

    # After holder exits, acquisition succeeds.
    with RunLock(lock_path) as after:
        assert after.locked


def test_run_lock_busy_across_subprocess(tmp_path: Path) -> None:
    lock_path = tmp_path / "run.lock"
    child_code = (
        "import sys\n"
        "from pathlib import Path\n"
        "from shop_scraper.pipeline.lock import RunLock, RunLockBusy\n"
        "try:\n"
        "    with RunLock(Path(sys.argv[1])):\n"
        "        print('ACQUIRED')\n"
        "except RunLockBusy:\n"
        "    print('BUSY')\n"
        "    sys.exit(3)\n"
    )

    with RunLock(lock_path):
        busy_proc = subprocess.run(
            [sys.executable, "-c", child_code, str(lock_path)],
            capture_output=True,
            text=True,
            timeout=10,
        )
        assert busy_proc.returncode == 3, busy_proc.stderr
        assert "BUSY" in busy_proc.stdout

    ok_proc = subprocess.run(
        [sys.executable, "-c", child_code, str(lock_path)],
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert ok_proc.returncode == 0, ok_proc.stderr
    assert "ACQUIRED" in ok_proc.stdout


def test_run_lock_repr_does_not_leak_full_path(tmp_path: Path) -> None:
    secret_dir = tmp_path / "synth-secret-dir-999"
    lock = RunLock(secret_dir / "run.lock")
    assert "synth-secret-dir-999" not in repr(lock)
    assert "synth-secret-dir-999" not in str(lock)
