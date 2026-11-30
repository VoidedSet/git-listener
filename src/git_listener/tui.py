"""Rich-powered TUI console monitor with animations, merged logs, and key input."""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
import sys
from typing import Any

from rich.console import Console, Group
from rich.layout import Layout
from rich.live import Live
from rich.panel import Panel
from rich.spinner import Spinner
from rich.table import Table
from rich.text import Text


IS_WINDOWS = sys.platform == "win32"


class KeyReader:
    """Cross-platform non-blocking single-key reader for Windows and Linux/macOS."""

    def __init__(self) -> None:
        self._old_settings: Any = None
        self._is_tty = sys.stdin.isatty()

    def __enter__(self) -> KeyReader:
        if not IS_WINDOWS and self._is_tty:
            import termios
            import tty

            self._old_settings = termios.tcgetattr(sys.stdin.fileno())
            tty.setcbreak(sys.stdin.fileno())
        return self

    def __exit__(self, *_: object) -> None:
        if not IS_WINDOWS and self._is_tty and self._old_settings is not None:
            import termios

            termios.tcsetattr(sys.stdin.fileno(), termios.TCSADRAIN, self._old_settings)

    def read_key(self) -> str | None:
        """Return a single lowercase character if pressed, otherwise None."""
        if IS_WINDOWS:
            import msvcrt

            if msvcrt.kbhit():
                ch = msvcrt.getwch()
                if ch in ("\x00", "\xe0"):
                    # Discard extended key second byte
                    if msvcrt.kbhit():
                        msvcrt.getwch()
                    return None
                return ch.lower()
            return None

        if not self._is_tty:
            return None
        import select

        ready, _, _ = select.select([sys.stdin], [], [], 0)
        if ready:
            ch = sys.stdin.read(1)
            return ch.lower() if ch else None
        return None


@dataclass
class MonitorState:
    """Mutable state rendered by the TUI monitor."""

    repo_name: str
    repo_root: Path
    remote: str
    branch: str
    local_sha: str
    remote_sha: str
    command: str
    cwd: Path
    interval: int
    phase: str = "listening"
    status_detail: str = "Starting..."
    last_pull_at: str = "Never"
    last_commit_summary: str = "-"
    active_pid: int | None = None
    pending_remote_sha: str | None = None
    logs: deque[Text] = field(default_factory=lambda: deque(maxlen=400))


def _timestamp() -> str:
    return datetime.now().strftime("%H:%M:%S")


class MonitorUI:
    """Renders the split-pane TUI monitor using `rich.live.Live`."""

    def __init__(self, state: MonitorState, console: Console | None = None) -> None:
        self.state = state
        self.console = console or Console()
        self._spinner = Spinner("dots", style="bold cyan")
        self._live: Live | None = None

    def add_event(self, message: str, style: str = "cyan") -> None:
        line = Text()
        line.append(f"[{_timestamp()}] ", style="dim")
        line.append(message, style=style)
        self.state.logs.append(line)

    def add_cmd_output(self, raw_line: str) -> None:
        line = Text()
        line.append(f"[{_timestamp()}] ", style="dim")
        line.append("│ ", style="bright_black")
        line.append(raw_line)
        self.state.logs.append(line)

    def _phase_badge(self) -> tuple[str, str]:
        mapping = {
            "listening": ("LISTENING", "bold cyan"),
            "checking": ("CHECKING REMOTE", "bold blue"),
            "pulling": ("PULLING", "bold magenta"),
            "running": ("RUNNING TASK", "bold green"),
            "approval": ("APPROVAL NEEDED", "bold black on yellow"),
            "error": ("ATTENTION", "bold red"),
        }
        return mapping.get(self.state.phase, (self.state.phase.upper(), "bold white"))

    def _build_header(self) -> Panel:
        s = self.state
        badge_text, badge_style = self._phase_badge()

        grid = Table.grid(expand=True)
        grid.add_column(ratio=1)
        grid.add_column(ratio=1)

        left = Text()
        left.append("Repo: ", style="dim")
        left.append(f"{s.repo_name}", style="bold white")
        left.append(f"  ({s.remote}/{s.branch})\n", style="cyan")
        left.append("Local: ", style="dim")
        left.append(s.local_sha[:7], style="yellow")
        left.append("  →  Remote: ", style="dim")
        remote_style = "green" if s.remote_sha == s.local_sha else "bold magenta"
        left.append(s.remote_sha[:7] if s.remote_sha else "unknown", style=remote_style)
        left.append(f"\nLast pull: ", style="dim")
        left.append(f"{s.last_pull_at}", style="white")
        if s.last_commit_summary and s.last_commit_summary != "-":
            left.append(f"  ({s.last_commit_summary[:48]})", style="dim")

        right = Table.grid(padding=(0, 1))
        right.add_column()
        right.add_column()

        status_line = Text()
        status_line.append(f" {badge_text} ", style=badge_style)
        status_line.append(f"  {s.status_detail}", style="white")

        spinner_cell: Any = self._spinner if s.phase != "approval" else Text("⚠", style="bold yellow")
        right.add_row(spinner_cell, status_line)

        cmd_line = Text()
        cmd_line.append("Cmd: ", style="dim")
        cmd_line.append(s.command if s.command else "(none — pull only)", style="green" if s.command else "dim")
        if s.active_pid is not None:
            cmd_line.append(f"  [PID {s.active_pid}]", style="bold green")
        right.add_row("", cmd_line)

        cwd_line = Text()
        cwd_line.append("Path: ", style="dim")
        cwd_line.append(str(s.cwd), style="dim white")
        right.add_row("", cwd_line)

        grid.add_row(left, right)
        return Panel(
            grid,
            title="[bold cyan]git-listener[/bold cyan] [dim]Console Monitor[/dim]",
            border_style="cyan" if s.phase != "approval" else "yellow",
            padding=(0, 1),
        )

    def _build_approval_banner(self) -> Panel:
        s = self.state
        sha_short = s.pending_remote_sha[:7] if s.pending_remote_sha else "new"
        msg = Text()
        msg.append("New remote commit ", style="bold yellow")
        msg.append(f"({sha_short})", style="bold magenta")
        msg.append(f" detected while active task (PID {s.active_pid}) is running.\n", style="bold yellow")
        msg.append("Disband the current task, pull updates, and re-run?  ", style="white")
        msg.append("[Y / Enter]", style="bold green")
        msg.append(" Approve & Restart    ", style="dim")
        msg.append("[N]", style="bold red")
        msg.append(" Keep running", style="dim")
        return Panel(msg, border_style="bold yellow", title="[bold yellow]Action Required[/bold yellow]")

    def _build_logs_panel(self) -> Panel:
        reserved = 12 if self.state.phase == "approval" else 7
        max_visible = max(6, self.console.size.height - reserved)
        visible_lines = list(self.state.logs)[-max_visible:]
        content: Any = Group(*visible_lines) if visible_lines else Text("Waiting for events...", style="dim")
        return Panel(
            content,
            title="[bold white]Execution & Event Logs[/bold white]",
            border_style="bright_black",
            padding=(0, 1),
        )

    def _build_footer(self) -> Text:
        footer = Text()
        footer.append(" [r]", style="bold cyan")
        footer.append(" Check now   ", style="dim")
        footer.append("[k]", style="bold yellow")
        footer.append(" Stop active task   ", style="dim")
        footer.append("[c]", style="bold white")
        footer.append(" Clear logs   ", style="dim")
        footer.append("[q]", style="bold red")
        footer.append(" Quit", style="dim")
        return footer

    def render(self) -> Layout:
        layout = Layout()
        if self.state.phase == "approval":
            layout.split_column(
                Layout(self._build_header(), name="header", size=5),
                Layout(self._build_approval_banner(), name="alert", size=4),
                Layout(self._build_logs_panel(), name="logs"),
                Layout(self._build_footer(), name="footer", size=1),
            )
        else:
            layout.split_column(
                Layout(self._build_header(), name="header", size=5),
                Layout(self._build_logs_panel(), name="logs"),
                Layout(self._build_footer(), name="footer", size=1),
            )
        return layout

    def start(self) -> Live:
        self._live = Live(
            self.render(),
            console=self.console,
            screen=True,
            refresh_per_second=12,
            auto_refresh=False,
        )
        return self._live

    def refresh(self) -> None:
        if self._live is not None:
            self._live.update(self.render(), refresh=True)
