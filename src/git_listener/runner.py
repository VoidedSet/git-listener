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

_PS_PREFIXES = (
    "invoke-",
    "get-",
    "set-",
    "new-",
    "remove-",
    "start-",
    "stop-",
    "test-",
    "write-",
    "select-",
    "convert",
    "format-",
    "$env:",
)


def _is_powershell_cmd(cmd: str) -> bool:
    """Return True when `cmd` appears to use PowerShell cmdlets or scripts."""
    stripped = cmd.lstrip().lower()
    if stripped.startswith(_PS_PREFIXES):
        return True
    first_token = stripped.split(maxsplit=1)[0] if stripped else ""
    return first_token.endswith(".ps1")


class ManagedProcess:
    """Runs a command or multi-step procedure asynchronously and streams merged output."""

    def __init__(self, command: str | list[str], cwd: Path) -> None:
        self.steps: list[str] = [command] if isinstance(command, str) else [c for c in command if c]
        if not self.steps:
            raise ValueError("At least one command step is required.")
        self.command = self.steps[0] if len(self.steps) == 1 else " && ".join(self.steps)
        self.cwd = cwd
        self.output_queue: queue.Queue[str] = queue.Queue()
        self._exit_notified = False
        self._stop_requested = False
        self._final_code: int | None = None
        self._proc_lock = threading.Lock()
        self._proc = self._spawn_step(0)

        self._reader_thread = threading.Thread(
            target=self._run_sequence,
            name=f"git-listener-proc-{self._proc.pid}",
            daemon=True,
        )
        self._reader_thread.start()

    def _spawn_step(self, step_idx: int) -> subprocess.Popen[str]:
        cmd = self.steps[step_idx]
        if len(self.steps) > 1:
            self.output_queue.put(f"[step {step_idx + 1}/{len(self.steps)}] ▶ {cmd}")
        use_ps = IS_WINDOWS and _is_powershell_cmd(cmd)
        target: str | list[str] = (
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", cmd]
            if use_ps
            else cmd
        )
        popen_kwargs: dict[str, object] = {
            "shell": not use_ps,
            "cwd": str(self.cwd),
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
        return subprocess.Popen(target, **popen_kwargs)  # type: ignore[arg-type]

    @property
    def pid(self) -> int:
        with self._proc_lock:
            return self._proc.pid

    def _run_sequence(self) -> None:
        step_idx = 0
        while True:
            with self._proc_lock:
                proc = self._proc
            assert proc.stdout is not None
            try:
                for line in proc.stdout:
                    self.output_queue.put(line.rstrip("\r\n"))
            finally:
                try:
                    proc.stdout.close()
                except OSError:
                    pass

            code = proc.wait()
            if self._stop_requested or code != 0 or step_idx + 1 >= len(self.steps):
                self._final_code = code
                return

            step_idx += 1
            try:
                next_proc = self._spawn_step(step_idx)
            except OSError as exc:
                self.output_queue.put(f"[step {step_idx + 1}/{len(self.steps)}] ✗ Failed to start: {exc}")
                self._final_code = 1
                return
            with self._proc_lock:
                self._proc = next_proc

    def is_running(self) -> bool:
        return self._final_code is None

    def exit_code(self) -> int | None:
        return self._final_code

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
        code = self._final_code
        if code is not None and not self._exit_notified:
            self._exit_notified = True
            self._reader_thread.join(timeout=0.5)
            return code
        return None

    def stop_gracefully(self, timeout: float = 4.0) -> int | None:
        """Terminate the process and its children gracefully, then force-kill if needed."""
        self._stop_requested = True
        with self._proc_lock:
            proc = self._proc

        if proc.poll() is not None:
            self._reader_thread.join(timeout=0.5)
            return self._final_code if self._final_code is not None else proc.returncode

        if IS_WINDOWS:
            try:
                proc.send_signal(signal.CTRL_BREAK_EVENT)
            except (OSError, ValueError):
                pass
            try:
                proc.terminate()
            except OSError:
                pass

            try:
                proc.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                subprocess.run(
                    ["taskkill", "/T", "/F", "/PID", str(proc.pid)],
                    capture_output=True,
                    check=False,
                )
                try:
                    proc.wait(timeout=2.0)
                except subprocess.TimeoutExpired:
                    proc.kill()
        else:
            try:
                pgid = os.getpgid(proc.pid)
                os.killpg(pgid, signal.SIGTERM)
            except OSError:
                try:
                    proc.terminate()
                except OSError:
                    pass

            try:
                proc.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                try:
                    pgid = os.getpgid(proc.pid)
                    os.killpg(pgid, signal.SIGKILL)
                except OSError:
                    proc.kill()
                try:
                    proc.wait(timeout=2.0)
                except subprocess.TimeoutExpired:
                    pass

        self._reader_thread.join(timeout=0.5)
        self._exit_notified = True
        return self._final_code if self._final_code is not None else proc.returncode
