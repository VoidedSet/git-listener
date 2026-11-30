"""Cross-platform subprocess runner with live merged output and tree termination."""

from __future__ import annotations

import os
from pathlib import Path
import queue
import signal
import subprocess
import sys
import threading


IS_WINDOWS = sys.platform == "win32"


class ManagedProcess:
    """Runs a shell command asynchronously and streams its merged stdout/stderr."""

    def __init__(self, command: str, cwd: Path) -> None:
        self.command = command
        self.cwd = cwd
        self.output_queue: queue.Queue[str] = queue.Queue()
        self._exit_notified = False

        popen_kwargs: dict[str, object] = {
            "shell": True,
            "cwd": str(cwd),
            "stdout": subprocess.PIPE,
            "stderr": subprocess.STDOUT,
            "stdin": subprocess.DEVNULL,
            "text": True,
            "encoding": "utf-8",
            "errors": "replace",
            "bufsize": 1,
        }
        if IS_WINDOWS:
            popen_kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
        else:
            popen_kwargs["start_new_session"] = True

        self._proc = subprocess.Popen(command, **popen_kwargs)  # type: ignore[arg-type]
        self._reader_thread = threading.Thread(
            target=self._read_output,
            name=f"git-listener-proc-{self._proc.pid}",
            daemon=True,
        )
        self._reader_thread.start()

    @property
    def pid(self) -> int:
        return self._proc.pid

    def _read_output(self) -> None:
        assert self._proc.stdout is not None
        try:
            for line in self._proc.stdout:
                self.output_queue.put(line.rstrip("\r\n"))
        finally:
            try:
                self._proc.stdout.close()
            except OSError:
                pass

    def is_running(self) -> bool:
        return self._proc.poll() is None

    def exit_code(self) -> int | None:
        return self._proc.poll()

    def drain_output(self, max_lines: int = 200) -> list[str]:
        """Return any buffered output lines currently available."""
        lines: list[str] = []
        for _ in range(max_lines):
            try:
                lines.append(self.output_queue.get_nowait())
            except queue.Empty:
                break
        return lines

    def consume_exit_code_once(self) -> int | None:
        """Return the exit code exactly once after the process finishes."""
        code = self._proc.poll()
        if code is not None and not self._exit_notified:
            self._exit_notified = True
            self._reader_thread.join(timeout=0.5)
            return code
        return None

    def stop_gracefully(self, timeout: float = 4.0) -> int | None:
        """Terminate the process and its children gracefully, then force-kill if needed."""
        if self._proc.poll() is not None:
            self._reader_thread.join(timeout=0.5)
            return self._proc.returncode

        if IS_WINDOWS:
            try:
                self._proc.send_signal(signal.CTRL_BREAK_EVENT)
            except (OSError, ValueError):
                pass
            try:
                self._proc.terminate()
            except OSError:
                pass

            try:
                self._proc.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                subprocess.run(
                    ["taskkill", "/T", "/F", "/PID", str(self._proc.pid)],
                    capture_output=True,
                    check=False,
                )
                try:
                    self._proc.wait(timeout=2.0)
                except subprocess.TimeoutExpired:
                    self._proc.kill()
        else:
            try:
                pgid = os.getpgid(self._proc.pid)
                os.killpg(pgid, signal.SIGTERM)
            except OSError:
                try:
                    self._proc.terminate()
                except OSError:
                    pass

            try:
                self._proc.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                try:
                    pgid = os.getpgid(self._proc.pid)
                    os.killpg(pgid, signal.SIGKILL)
                except OSError:
                    self._proc.kill()
                try:
                    self._proc.wait(timeout=2.0)
                except subprocess.TimeoutExpired:
                    pass

        self._reader_thread.join(timeout=0.5)
        self._exit_notified = True
        return self._proc.poll()
