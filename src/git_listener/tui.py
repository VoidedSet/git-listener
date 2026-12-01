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

from git_listener.config import CommandEntry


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
        """Return a normalized key name or single lowercase character, or None."""
        if IS_WINDOWS:
            import msvcrt

            if msvcrt.kbhit():
                ch = msvcrt.getwch()
                if ch in ("\x00", "\xe0"):
                    # Extended key always delivers a second scan-code char immediately.
                    ext = msvcrt.getwch()
                    if ext == "H":
                        return "up"
                    if ext == "P":
                        return "down"
                    if ext == "I":
                        return "pgup"
                    if ext == "Q":
                        return "pgdn"
                    if ext == "O":
                        return "end"
                    return None
                if ch == "\x1b":
                    if msvcrt.kbhit():
                        seq = msvcrt.getwch()
                        if seq in ("[", "O") and msvcrt.kbhit():
                            code = msvcrt.getwch()
                            if code == "A":
                                return "up"
                            if code == "B":
                                return "down"
                            if code == "F":
                                return "end"
                            if code in ("5", "6") and msvcrt.kbhit():
                                tilde = msvcrt.getwch()
                                if tilde == "~":
                                    return "pgup" if code == "5" else "pgdn"
                        return None
                    return "esc"
                return ch.lower()
            return None

        if not self._is_tty:
            return None
        import select

        ready, _, _ = select.select([sys.stdin], [], [], 0)
        if not ready:
            return None
        ch = sys.stdin.read(1)
        if ch == "\x1b":
            # Check for ANSI arrow/page escape sequence
            if select.select([sys.stdin], [], [], 0.01)[0]:
                seq = sys.stdin.read(1)
                if seq == "[" and select.select([sys.stdin], [], [], 0.01)[0]:
                    code = sys.stdin.read(1)
                    if code == "A":
                        return "up"
                    if code == "B":
                        return "down"
                    if code == "F":
                        return "end"
                    if code in ("5", "6", "4") and select.select([sys.stdin], [], [], 0.01)[0]:
                        tilde = sys.stdin.read(1)
                        if tilde == "~":
                            return {"5": "pgup", "6": "pgdn", "4": "end"}[code]
            return "esc"
        return ch.lower() if ch else None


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
    available_branches: list[str] = field(default_factory=list)
    selected_branch_idx: int = 0
    available_commands: list[CommandEntry] = field(default_factory=list)
    selected_cmd_idx: int = 0
    expanded_cmd_indices: set[int] = field(default_factory=set)
    cpu_percent: float = 0.0
    ram_percent: float = 0.0
    log_scroll_offset: int = 0
    logs: deque[Text] = field(default_factory=lambda: deque(maxlen=2000))


def _timestamp() -> str:
    return datetime.now().strftime("%H:%M:%S")


def marquee_text(text: str, width: int, tick: int, speed: int = 2) -> str:
    """Return a horizontally sliding window of `text` when it exceeds `width`."""
    if width <= 0:
        return ""
    if len(text) <= width:
        return text
    separator = "   •   "
    loop_str = text + separator
    offset = (tick // max(1, speed)) % len(loop_str)
    doubled = loop_str + loop_str
    return doubled[offset : offset + width]


class MonitorUI:
    """Renders the split-pane TUI monitor using `rich.live.Live`."""

    def __init__(self, state: MonitorState, console: Console | None = None) -> None:
        self.state = state
        self.console = console or Console()
        self._spinner = Spinner("dots", style="bold cyan")
        self._live: Live | None = None
        self._tick = 0

    def add_event(self, message: str, style: str = "cyan") -> None:
        line = Text()
        line.append(f"[{_timestamp()}] ", style="dim")
        line.append(message, style=style)
        self.state.logs.append(line)
        if self.state.log_scroll_offset > 0:
            self.state.log_scroll_offset = min(
                len(self.state.logs), self.state.log_scroll_offset + 1
            )

    def add_cmd_output(self, raw_line: str) -> None:
        line = Text()
        line.append(f"[{_timestamp()}] ", style="dim")
        line.append("│ ", style="bright_black")
        line.append(raw_line)
        self.state.logs.append(line)
        if self.state.log_scroll_offset > 0:
            self.state.log_scroll_offset = min(
                len(self.state.logs), self.state.log_scroll_offset + 1
            )

    def scroll_logs(self, delta: int) -> None:
        """Scroll log history (`delta > 0` scrolls up, `delta < 0` scrolls down)."""
        max_offset = max(0, len(self.state.logs) - 5)
        self.state.log_scroll_offset = max(
            0, min(max_offset, self.state.log_scroll_offset + delta)
        )

    def scroll_to_bottom(self) -> None:
        """Return to auto-following the latest log output."""
        self.state.log_scroll_offset = 0

    def _phase_badge(self) -> tuple[str, str]:
        mapping = {
            "listening": ("LISTENING", "bold cyan"),
            "checking": ("CHECKING REMOTE", "bold blue"),
            "pulling": ("PULLING", "bold magenta"),
            "running": ("RUNNING TASK", "bold green"),
            "approval": ("APPROVAL NEEDED", "bold black on yellow"),
            "branch_select": ("SWITCH BRANCH", "bold black on cyan"),
            "cmd_select": ("SWITCH COMMAND", "bold black on green"),
            "error": ("ATTENTION", "bold red"),
        }
        return mapping.get(self.state.phase, (self.state.phase.upper(), "bold white"))

    @staticmethod
    def _meter_column(percent: float, height: int = 3) -> list[tuple[str, str]]:
        """Return top-to-bottom `(char, style)` cells for a vertical usage bar."""
        clamped = max(0.0, min(100.0, percent))
        color = "green" if clamped < 50 else ("yellow" if clamped < 80 else "red")
        step = 100.0 / height
        cells: list[tuple[str, str]] = []
        for row_from_bottom in range(height - 1, -1, -1):
            low = row_from_bottom * step
            if clamped >= low + step * 0.75:
                cells.append(("██", color))
            elif clamped >= low + step * 0.25:
                cells.append(("▄▄", color))
            else:
                cells.append(("░░", "bright_black"))
        return cells

    def _build_perf_bars(self) -> Text:
        cpu_cells = self._meter_column(self.state.cpu_percent, height=3)
        ram_cells = self._meter_column(self.state.ram_percent, height=3)
        out = Text()
        for (c_ch, c_st), (r_ch, r_st) in zip(cpu_cells, ram_cells):
            out.append("  ")
            out.append(c_ch, style=c_st)
            out.append("    ")
            out.append(r_ch, style=r_st)
            out.append("\n")
        cpu_pct = int(round(self.state.cpu_percent))
        ram_pct = int(round(self.state.ram_percent))
        out.append(f"C{cpu_pct:>2}% ", style="bold white")
        out.append(f"R{ram_pct:>2}%", style="bold white")
        return out

    def _build_header(self) -> Panel:
        s = self.state
        badge_text, badge_style = self._phase_badge()

        grid = Table.grid(expand=True)
        grid.add_column(ratio=1)
        grid.add_column(ratio=1)
        grid.add_column(width=12, justify="right")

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
            marquee_width = max(20, (self.console.size.width // 2) - 28)
            sliding = marquee_text(s.last_commit_summary, marquee_width, self._tick, speed=4)
            left.append(f"  ({sliding})", style="dim")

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

        grid.add_row(left, right, self._build_perf_bars())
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

    def _build_picker_panel(
        self,
        title: str,
        items: list[str],
        selected_idx: int,
        current_item: str,
        confirm_label: str,
        empty_msg: str,
        border_style: str = "bold cyan",
    ) -> Panel:
        lines: list[Text] = []
        if not items:
            lines.append(Text(empty_msg, style="yellow"))
        else:
            max_rows = 6
            total = len(items)
            start = max(0, min(selected_idx - max_rows // 2, total - max_rows))
            end = min(total, start + max_rows)
            for idx in range(start, end):
                item = items[idx]
                row = Text()
                is_selected = idx == selected_idx
                is_current = item == current_item
                row.append(" ▶ " if is_selected else "   ", style="bold cyan")
                row.append(f"{item}", style="bold white on blue" if is_selected else "white")
                if is_current:
                    row.append("  (active)", style="dim green")
                lines.append(row)

        hint = Text()
        hint.append("\n[↑/↓ or w/s]", style="bold cyan")
        hint.append(" Navigate   ", style="dim")
        hint.append("[Enter]", style="bold green")
        hint.append(f" {confirm_label}   ", style="dim")
        hint.append("[Esc]", style="bold red")
        hint.append(" Cancel", style="dim")
        lines.append(hint)
        return Panel(
            Group(*lines),
            border_style=border_style,
            title=title,
            padding=(0, 1),
        )

    def _build_command_picker(self) -> tuple[Panel, int]:
        s = self.state
        entries = s.available_commands
        lines: list[Text] = []
        if not entries:
            lines.append(
                Text("No commands configured. Run `git-listener init` to add commands.", style="yellow")
            )
        else:
            max_rows = 6
            total = len(entries)
            start = max(0, min(s.selected_cmd_idx - max_rows // 2, total - max_rows))
            end = min(total, start + max_rows)
            for idx in range(start, end):
                entry = entries[idx]
                is_selected = idx == s.selected_cmd_idx
                is_current = entry.name == s.command
                is_expanded = idx in s.expanded_cmd_indices

                row = Text()
                row.append(" ▶ " if is_selected else "   ", style="bold cyan")
                if entry.is_procedure:
                    arrow = "▾ " if is_expanded else "▸ "
                    row.append(arrow, style="bold magenta")
                    row.append(
                        f"{entry.name} ({len(entry.steps)} steps)",
                        style="bold white on blue" if is_selected else "bold white",
                    )
                else:
                    row.append("  ", style="dim")
                    row.append(
                        entry.name,
                        style="bold white on blue" if is_selected else "white",
                    )
                if is_current:
                    row.append("  (active)", style="dim green")
                lines.append(row)

                if entry.is_procedure and is_expanded:
                    for step_i, step in enumerate(entry.steps, start=1):
                        branch_char = "└─" if step_i == len(entry.steps) else "├─"
                        sub = Text()
                        sub.append(f"      {branch_char} ", style="magenta")
                        sub.append(f"{step_i}. ", style="dim cyan")
                        sub.append(step, style="dim white")
                        lines.append(sub)

        hint = Text()
        hint.append("\n[↑/↓ or w/s]", style="bold cyan")
        hint.append(" Navigate   ", style="dim")
        hint.append("[Enter]", style="bold green")
        hint.append(" Expand / Activate   ", style="dim")
        hint.append("[Esc]", style="bold red")
        hint.append(" Cancel", style="dim")
        lines.append(hint)
        box_size = min(16, max(5, len(lines) + 3))
        panel = Panel(
            Group(*lines),
            border_style="bold green",
            title="[bold green]Switch Active Command / Procedure[/bold green]",
            padding=(0, 1),
        )
        return panel, box_size

    def _build_logs_panel(self) -> Panel:
        reserved = (
            13
            if self.state.phase == "approval"
            else (17 if self.state.phase in ("branch_select", "cmd_select") else 8)
        )
        max_visible = max(6, self.console.size.height - reserved)
        all_logs = list(self.state.logs)
        total = len(all_logs)
        offset = max(0, min(self.state.log_scroll_offset, max(0, total - 1)))
        end = max(0, total - offset)
        start = max(0, end - max_visible)
        visible_lines = all_logs[start:end]
        content: Any = Group(*visible_lines) if visible_lines else Text("Waiting for events...", style="dim")

        if offset > 0:
            title = f"[bold white]Execution & Event Logs[/bold white] [bold yellow](↑ {offset} lines | End: bottom)[/bold yellow]"
        else:
            title = "[bold white]Execution & Event Logs[/bold white] [dim](auto-scroll)[/dim]"
        return Panel(
            content,
            title=title,
            border_style="bright_black",
            padding=(0, 1),
        )

    def _build_footer(self) -> Text:
        footer = Text()
        footer.append(" [r]", style="bold cyan")
        footer.append(" Refresh & Run  ", style="dim")
        footer.append("[b]", style="bold magenta")
        footer.append(" Branch  ", style="dim")
        footer.append("[m]", style="bold green")
        footer.append(" Cmd  ", style="dim")
        footer.append("[↑/↓]", style="bold white")
        footer.append(" Scroll  ", style="dim")
        footer.append("[k]", style="bold yellow")
        footer.append(" Stop  ", style="dim")
        footer.append("[c]", style="bold white")
        footer.append(" Clear  ", style="dim")
        footer.append("[q]", style="bold red")
        footer.append(" Quit", style="dim")
        return footer

    def render(self) -> Layout:
        layout = Layout()
        if self.state.phase == "approval":
            layout.split_column(
                Layout(self._build_header(), name="header", size=6),
                Layout(self._build_approval_banner(), name="alert", size=4),
                Layout(self._build_logs_panel(), name="logs"),
                Layout(self._build_footer(), name="footer", size=1),
            )
        elif self.state.phase == "branch_select":
            box_size = min(10, max(5, len(self.state.available_branches) + 4))
            picker = self._build_picker_panel(
                title=f"[bold cyan]Switch Remote Branch ({self.state.remote})[/bold cyan]",
                items=self.state.available_branches,
                selected_idx=self.state.selected_branch_idx,
                current_item=self.state.branch,
                confirm_label="Switch & Pull",
                empty_msg="No remote branches found.",
                border_style="bold cyan",
            )
            layout.split_column(
                Layout(self._build_header(), name="header", size=6),
                Layout(picker, name="branches", size=box_size),
                Layout(self._build_logs_panel(), name="logs"),
                Layout(self._build_footer(), name="footer", size=1),
            )
        elif self.state.phase == "cmd_select":
            picker, box_size = self._build_command_picker()
            layout.split_column(
                Layout(self._build_header(), name="header", size=6),
                Layout(picker, name="commands", size=box_size),
                Layout(self._build_logs_panel(), name="logs"),
                Layout(self._build_footer(), name="footer", size=1),
            )
        else:
            layout.split_column(
                Layout(self._build_header(), name="header", size=6),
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
        self._tick += 1
        if self._live is not None:
            self._live.update(self.render(), refresh=True)
