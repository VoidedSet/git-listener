"""CLI entry point and main remote-polling monitor loop."""

from __future__ import annotations

import argparse
from datetime import datetime
from pathlib import Path
import sys
import time

from rich.console import Console
from rich.prompt import Confirm
from rich.table import Table

from git_listener import __version__
from git_listener.config import (
    ListenerConfig,
    PROMPTS_FILE_NAME,
    ensure_prompts_file,
    find_config_path,
    load_config,
    prompt_initial_config,
    resolve_cwd,
    save_config,
)
from git_listener.git_ops import (
    GitError,
    TrackingInfo,
    commit_and_push_file,
    find_repo_root,
    get_commit_summary,
    get_local_sha,
    get_remote_sha,
    get_tracking_info,
    list_remote_branches,
    pull_ff_only,
    switch_branch,
)
from git_listener.runner import ManagedProcess
from git_listener.tui import KeyReader, MonitorState, MonitorUI


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="git-listener",
        description="Watch a git remote for pushes, auto-pull safely, and run custom commands in a live TUI.",
    )
    parser.add_argument(
        "action",
        nargs="?",
        choices=["listen", "init", "status"],
        default="listen",
        help="Action to perform (default: listen).",
    )
    parser.add_argument("--cmd", help="Command to run after each successful pull.")
    parser.add_argument("--cwd", help="Directory to run the command in (default: repo root).")
    parser.add_argument("--interval", type=int, help="Polling interval in seconds (min 2).")
    parser.add_argument("--remote", help="Git remote name to watch (default: tracked upstream or origin).")
    parser.add_argument("--branch", help="Git branch name to watch (default: tracked upstream or current branch).")
    parser.add_argument(
        "--auto-restart",
        action="store_true",
        help="Automatically disband a running task on new push without asking for approval.",
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="Check remote once, pull and run command if behind, then exit.",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    return parser


def _resolve_config(
    repo_root: Path,
    args: argparse.Namespace,
    console: Console,
) -> tuple[ListenerConfig, bool]:
    loaded, _ = load_config(repo_root)
    is_first_setup = False
    if loaded is None and not args.cmd and not args.once:
        loaded = prompt_initial_config(repo_root, console=console)
        is_first_setup = True
    config = loaded or ListenerConfig()

    if args.cmd is not None:
        config.command = args.cmd
        if args.cmd not in config.commands:
            config.commands.append(args.cmd)
        config.active_command_index = config.commands.index(args.cmd)
    if args.cwd is not None:
        config.cwd = args.cwd
    if args.interval is not None:
        config.interval = max(2, args.interval)
    if args.remote is not None:
        config.remote = args.remote
    if args.branch is not None:
        config.branch = args.branch
    if args.auto_restart:
        config.auto_restart = True
    return config, is_first_setup


def _maybe_publish_prompts(
    repo_root: Path,
    tracking: TrackingInfo,
    config: ListenerConfig,
    console: Console,
) -> None:
    """Create and push `GIT_LISTENER_PROMPTS.md` once if it does not exist yet."""
    if (repo_root / PROMPTS_FILE_NAME).exists():
        return
    if not Confirm.ask(
        f"Create & push [bold cyan]{PROMPTS_FILE_NAME}[/bold cyan] (AI committer prompts) once?",
        default=True,
        console=console,
    ):
        return
    prompts_path, created = ensure_prompts_file(
        repo_root,
        config.commands or ([config.command] if config.command else []),
        cwd=config.cwd,
    )
    if created:
        ok, msg = commit_and_push_file(
            repo_root,
            prompts_path,
            tracking.remote,
            tracking.branch,
        )
        style = "green" if ok else "yellow"
        console.print(f"[{style}]{msg}[/{style}]\n")


def _cmd_status(
    tracking: TrackingInfo,
    config: ListenerConfig | None,
    cfg_path: Path | None,
    console: Console,
) -> int:
    local_sha = get_local_sha(tracking.repo_root)
    try:
        remote_sha = get_remote_sha(tracking.repo_root, tracking.remote, tracking.branch) or "not found"
    except GitError as exc:
        remote_sha = f"error ({exc})"

    table = Table(title=f"git-listener status — {tracking.repo_root.name}", border_style="cyan")
    table.add_column("Setting", style="bold cyan")
    table.add_column("Value", style="white")
    table.add_row("Repository", str(tracking.repo_root))
    table.add_row("Tracking", f"{tracking.remote}/{tracking.branch}")
    table.add_row("Local HEAD", f"{local_sha[:7]} ({get_commit_summary(tracking.repo_root, local_sha)})")
    table.add_row("Remote HEAD", remote_sha[:7] if len(remote_sha) == 40 else remote_sha)
    table.add_row("Config file", str(cfg_path) if cfg_path else "Not configured (run `git-listener init`)")
    if config:
        table.add_row("Command", config.command or "(none)")
        table.add_row("Working dir", str(resolve_cwd(tracking.repo_root, config.cwd)))
        table.add_row("Interval", f"{config.interval}s")
        table.add_row("Auto-restart", str(config.auto_restart))
    console.print(table)
    return 0


def _run_once(
    tracking: TrackingInfo,
    config: ListenerConfig,
    console: Console,
) -> int:
    local_sha = get_local_sha(tracking.repo_root)
    remote_sha = get_remote_sha(tracking.repo_root, tracking.remote, tracking.branch)
    if not remote_sha:
        console.print(f"[yellow]Remote branch {tracking.remote}/{tracking.branch} not found.[/yellow]")
        return 1
    if remote_sha == local_sha:
        console.print(f"[green]Up to date[/green] ({local_sha[:7]}).")
        return 0

    console.print(f"[magenta]New commit detected:[/magenta] {local_sha[:7]} → {remote_sha[:7]}. Pulling...")
    pull_res = pull_ff_only(tracking.repo_root, tracking.remote, tracking.branch)
    if not pull_res.success:
        console.print(f"[red]Pull failed:[/red] {pull_res.message}")
        return 1

    console.print(f"[green]✓ Pull successful:[/green] {pull_res.commit_summary}")
    if config.command:
        cwd = resolve_cwd(tracking.repo_root, config.cwd)
        console.print(f"[cyan]▶ Running:[/cyan] {config.command} [dim](in {cwd})[/dim]")
        proc = ManagedProcess(config.command, cwd)
        try:
            while proc.is_running():
                for line in proc.drain_output():
                    console.print(line, markup=False)
                time.sleep(0.05)
            for line in proc.drain_output():
                console.print(line, markup=False)
            code = proc.exit_code() or 0
            console.print(f"[{'green' if code == 0 else 'red'}]Task exited with code {code}.[/]")
            return code
        except KeyboardInterrupt:
            proc.stop_gracefully()
            return 130
    return 0


def _stop_active_proc(ui: MonitorUI, active_proc: ManagedProcess | None) -> None:
    """Stop `active_proc` gracefully and flush remaining output into the UI."""
    if active_proc is not None and active_proc.is_running():
        active_proc.stop_gracefully()
        for line in active_proc.drain_output():
            ui.add_cmd_output(line)
    ui.state.active_pid = None


def _pull_and_start(
    ui: MonitorUI,
    tracking: TrackingInfo,
    config: ListenerConfig,
    cmd_cwd: Path,
) -> ManagedProcess | None:
    ui.state.phase = "pulling"
    ui.state.status_detail = f"Pulling from {tracking.remote}/{tracking.branch}..."
    ui.refresh()

    pull_res = pull_ff_only(tracking.repo_root, tracking.remote, tracking.branch)
    if not pull_res.success:
        ui.state.phase = "error"
        ui.state.status_detail = "Pull failed (local changes or diverged)"
        ui.add_event(f"✗ Pull failed: {pull_res.message}", style="bold red")
        return None

    ui.state.local_sha = pull_res.new_sha
    ui.state.remote_sha = pull_res.new_sha
    ui.state.last_pull_at = datetime.now().strftime("%H:%M:%S")
    ui.state.last_commit_summary = pull_res.commit_summary
    ui.add_event(f"✓ Pull successful ({pull_res.commit_summary})", style="bold green")

    if not config.command:
        ui.state.phase = "listening"
        return None

    ui.add_event(f"▶ Running: {config.command}  [in {cmd_cwd}]", style="bold cyan")
    try:
        proc = ManagedProcess(config.command, cmd_cwd)
        ui.state.active_pid = proc.pid
        ui.state.phase = "running"
        ui.state.status_detail = f"Running PID {proc.pid}"
        return proc
    except OSError as exc:
        ui.add_event(f"✗ Failed to start command: {exc}", style="bold red")
        ui.state.phase = "error"
        ui.state.status_detail = "Command start failed"
        return None


def _run_monitor(
    tracking: TrackingInfo,
    config: ListenerConfig,
    console: Console,
) -> int:
    cmd_cwd = resolve_cwd(tracking.repo_root, config.cwd)
    if config.command and not cmd_cwd.is_dir():
        console.print(f"[red]Configured working directory does not exist:[/red] {cmd_cwd}")
        return 1

    local_sha = get_local_sha(tracking.repo_root)
    state = MonitorState(
        repo_name=tracking.repo_root.name,
        repo_root=tracking.repo_root,
        remote=tracking.remote,
        branch=tracking.branch,
        local_sha=local_sha,
        remote_sha=local_sha,
        command=config.command,
        cwd=cmd_cwd,
        interval=config.interval,
        last_commit_summary=get_commit_summary(tracking.repo_root, local_sha),
    )
    ui = MonitorUI(state, console=console)
    ui.add_event(
        f"Connected to {tracking.repo_root.name} ({tracking.remote}/{tracking.branch}), polling every {config.interval}s.",
        style="cyan",
    )

    active_proc: ManagedProcess | None = None
    snoozed_sha: str | None = None
    next_check_at = time.monotonic()  # Check immediately on start

    try:
        with ui.start(), KeyReader() as keys:
            while True:
                # 1. Stream any new output from active process
                if active_proc is not None:
                    for line in active_proc.drain_output():
                        ui.add_cmd_output(line)
                    finished_code = active_proc.consume_exit_code_once()
                    if finished_code is not None:
                        style = "bold green" if finished_code == 0 else "bold red"
                        ui.add_event(f"■ Task exited with code {finished_code}.", style=style)
                        active_proc = None
                        state.active_pid = None
                        snoozed_sha = None

                        # If we were waiting for approval and the task finished naturally, pull now
                        if state.phase == "approval":
                            state.pending_remote_sha = None
                            active_proc = _pull_and_start(ui, tracking, config, cmd_cwd)
                            next_check_at = time.monotonic() + config.interval
                        elif state.phase == "running":
                            state.phase = "listening"

                # 2. Handle keyboard input
                key = keys.read_key()
                if key == "q":
                    if active_proc is not None and active_proc.is_running():
                        ui.add_event("Stopping active task before exit...", style="yellow")
                        ui.refresh()
                        active_proc.stop_gracefully()
                    break
                elif key == "c":
                    state.logs.clear()
                    ui.add_event("Logs cleared.", style="dim")
                elif key == "k" and active_proc is not None and active_proc.is_running():
                    ui.add_event(f"Stopping active task (PID {active_proc.pid})...", style="yellow")
                    ui.refresh()
                    _stop_active_proc(ui, active_proc)
                    active_proc = None
                    state.phase = "listening"
                    ui.add_event("Task stopped by user.", style="yellow")
                elif key == "r" and state.phase not in ("approval", "branch_select", "cmd_select"):
                    snoozed_sha = None
                    next_check_at = time.monotonic()
                elif key == "m" and state.phase not in ("approval", "branch_select", "cmd_select"):
                    cmds = config.commands or ([config.command] if config.command else [])
                    state.available_commands = cmds
                    state.selected_cmd_idx = (
                        cmds.index(config.command) if config.command in cmds else 0
                    )
                    state.phase = "cmd_select"
                    state.status_detail = "Select active command"
                    continue
                elif key == "b" and state.phase not in ("approval", "branch_select", "cmd_select"):
                    state.phase = "checking"
                    state.status_detail = f"Fetching branches from {tracking.remote}..."
                    ui.refresh()
                    try:
                        branches = list_remote_branches(tracking.repo_root, tracking.remote)
                        state.available_branches = branches
                        state.selected_branch_idx = (
                            branches.index(tracking.branch) if tracking.branch in branches else 0
                        )
                        state.phase = "branch_select"
                        state.status_detail = "Select a branch"
                    except GitError as exc:
                        state.phase = "error"
                        state.status_detail = "Branch list failed"
                        ui.add_event(f"⚠ Failed to list branches: {exc}", style="yellow")
                    continue

                # 2b. Handle branch selection modal
                if state.phase == "branch_select":
                    total_b = len(state.available_branches)
                    if key == "up" and total_b > 0:
                        state.selected_branch_idx = (state.selected_branch_idx - 1) % total_b
                    elif key == "down" and total_b > 0:
                        state.selected_branch_idx = (state.selected_branch_idx + 1) % total_b
                    elif key in ("esc", "b"):
                        state.phase = "running" if active_proc else "listening"
                    elif key in ("\r", "\n") and total_b > 0:
                        target_branch = state.available_branches[state.selected_branch_idx]
                        if target_branch == tracking.branch:
                            state.phase = "running" if active_proc else "listening"
                            ui.add_event(f"Already on branch {tracking.branch}.", style="dim")
                        else:
                            if active_proc is not None and active_proc.is_running():
                                ui.add_event(
                                    f"Stopping active task (PID {active_proc.pid}) to switch branch...",
                                    style="yellow",
                                )
                                ui.refresh()
                                _stop_active_proc(ui, active_proc)
                                active_proc = None

                            state.phase = "pulling"
                            state.status_detail = f"Switching to {tracking.remote}/{target_branch}..."
                            ui.refresh()
                            sw_res = switch_branch(tracking.repo_root, tracking.remote, target_branch)
                            if not sw_res.success:
                                state.phase = "error"
                                state.status_detail = "Branch switch failed"
                                ui.add_event(f"✗ Branch switch failed: {sw_res.message}", style="bold red")
                            else:
                                tracking = TrackingInfo(
                                    repo_root=tracking.repo_root,
                                    remote=tracking.remote,
                                    branch=target_branch,
                                )
                                state.branch = target_branch
                                state.local_sha = sw_res.new_sha
                                state.remote_sha = sw_res.new_sha
                                state.last_pull_at = datetime.now().strftime("%H:%M:%S")
                                state.last_commit_summary = sw_res.commit_summary
                                snoozed_sha = None
                                config.branch = target_branch
                                cfg_file = find_config_path(tracking.repo_root)
                                if cfg_file is not None:
                                    save_config(tracking.repo_root, config, path=cfg_file)
                                ui.add_event(
                                    f"✓ Switched to {tracking.remote}/{target_branch} ({sw_res.commit_summary})",
                                    style="bold green",
                                )
                                if config.command:
                                    ui.add_event(f"▶ Running: {config.command}  [in {cmd_cwd}]", style="bold cyan")
                                    try:
                                        active_proc = ManagedProcess(config.command, cmd_cwd)
                                        state.active_pid = active_proc.pid
                                        state.phase = "running"
                                        state.status_detail = f"Running PID {active_proc.pid}"
                                    except OSError as exc:
                                        ui.add_event(f"✗ Failed to start command: {exc}", style="bold red")
                                        state.phase = "error"
                                else:
                                    state.phase = "listening"
                            next_check_at = time.monotonic() + config.interval

                # 2c. Handle command selection modal
                if state.phase == "cmd_select":
                    total_c = len(state.available_commands)
                    if key == "up" and total_c > 0:
                        state.selected_cmd_idx = (state.selected_cmd_idx - 1) % total_c
                    elif key == "down" and total_c > 0:
                        state.selected_cmd_idx = (state.selected_cmd_idx + 1) % total_c
                    elif key in ("esc", "m"):
                        state.phase = "running" if active_proc else "listening"
                    elif key in ("\r", "\n") and total_c > 0:
                        chosen_cmd = state.available_commands[state.selected_cmd_idx]
                        config.active_command_index = state.selected_cmd_idx
                        config.command = chosen_cmd
                        state.command = chosen_cmd
                        cfg_file = find_config_path(tracking.repo_root)
                        if cfg_file is not None:
                            save_config(tracking.repo_root, config, path=cfg_file)
                        state.phase = "running" if active_proc else "listening"
                        ui.add_event(f"✓ Active command set to: {chosen_cmd}", style="bold green")

                # 3. Handle approval state if active process & new push detected
                if state.phase == "approval":
                    if key in ("y", "\r", "\n"):
                        if active_proc is not None and active_proc.is_running():
                            ui.add_event(
                                f"Approved: disbanding task (PID {active_proc.pid})...",
                                style="yellow",
                            )
                            ui.refresh()
                            _stop_active_proc(ui, active_proc)
                            active_proc = None
                        state.pending_remote_sha = None
                        snoozed_sha = None
                        active_proc = _pull_and_start(ui, tracking, config, cmd_cwd)
                        next_check_at = time.monotonic() + config.interval
                    elif key == "n":
                        snoozed_sha = state.pending_remote_sha
                        state.pending_remote_sha = None
                        state.phase = "running" if active_proc else "listening"
                        ui.add_event(
                            "Declined restart; keeping current task running (press [r] anytime to check & pull).",
                            style="dim",
                        )
                        next_check_at = time.monotonic() + config.interval

                # 4. Periodic remote poll
                now = time.monotonic()
                if state.phase not in ("approval", "branch_select", "cmd_select") and now >= next_check_at:
                    prev_phase = "running" if active_proc is not None else "listening"
                    state.phase = "checking"
                    state.status_detail = f"Querying {tracking.remote}/{tracking.branch}..."
                    ui.refresh()

                    try:
                        remote_sha = get_remote_sha(
                            tracking.repo_root,
                            tracking.remote,
                            tracking.branch,
                        )
                        if remote_sha:
                            state.remote_sha = remote_sha
                        if remote_sha and remote_sha != state.local_sha and remote_sha != snoozed_sha:
                            ui.add_event(
                                f"★ Remote push detected: {state.local_sha[:7]} → {remote_sha[:7]}",
                                style="bold magenta",
                            )
                            if active_proc is not None and active_proc.is_running():
                                if config.auto_restart:
                                    ui.add_event(
                                        f"Auto-restart enabled: disbanding PID {active_proc.pid}...",
                                        style="yellow",
                                    )
                                    ui.refresh()
                                    active_proc.stop_gracefully()
                                    for line in active_proc.drain_output():
                                        ui.add_cmd_output(line)
                                    active_proc = None
                                    state.active_pid = None
                                    active_proc = _pull_and_start(ui, tracking, config, cmd_cwd)
                                else:
                                    state.phase = "approval"
                                    state.pending_remote_sha = remote_sha
                                    state.status_detail = "Awaiting user approval [Y/n]"
                            else:
                                active_proc = _pull_and_start(ui, tracking, config, cmd_cwd)
                        else:
                            state.phase = prev_phase
                    except GitError as exc:
                        state.phase = "error"
                        state.status_detail = "Remote check failed"
                        ui.add_event(f"⚠ Remote check error: {exc}", style="yellow")

                    next_check_at = time.monotonic() + config.interval

                # 5. Update countdown detail
                if state.phase in ("listening", "running", "error"):
                    remaining = max(0, int(next_check_at - time.monotonic()))
                    if active_proc is not None and active_proc.is_running():
                        state.status_detail = f"PID {active_proc.pid}  |  next check in {remaining}s"
                    else:
                        state.status_detail = f"Next check in {remaining}s"

                ui.refresh()
                time.sleep(0.1)
    except KeyboardInterrupt:
        if active_proc is not None and active_proc.is_running():
            active_proc.stop_gracefully()
        return 0

    return 0


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    console = Console()

    try:
        repo_root = find_repo_root()
        if args.action == "init":
            cfg = prompt_initial_config(repo_root, console=console)
            tracking = get_tracking_info(
                repo_root,
                remote_override=args.remote or cfg.remote,
                branch_override=args.branch or cfg.branch,
            )
            _maybe_publish_prompts(repo_root, tracking, cfg, console)
            return 0

        if args.action == "status":
            loaded, cfg_path = load_config(repo_root)
            tracking = get_tracking_info(
                repo_root,
                remote_override=args.remote or (loaded.remote if loaded else None),
                branch_override=args.branch or (loaded.branch if loaded else None),
            )
            return _cmd_status(tracking, loaded, cfg_path, console)

        config, is_first_setup = _resolve_config(repo_root, args, console)
        tracking = get_tracking_info(
            repo_root,
            remote_override=config.remote,
            branch_override=config.branch,
        )
        if is_first_setup:
            _maybe_publish_prompts(repo_root, tracking, config, console)

        if args.once:
            return _run_once(tracking, config, console)
        return _run_monitor(tracking, config, console)
    except GitError as exc:
        console.print(f"[bold red]Git error:[/bold red] {exc}")
        return 1
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
