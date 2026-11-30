"""Configuration loading, saving, and interactive first-run onboarding."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import tomllib

from rich.console import Console
from rich.panel import Panel
from rich.prompt import Confirm, IntPrompt, Prompt


ROOT_CONFIG_NAME = ".git-listener.toml"
GIT_DIR_CONFIG_REL = Path(".git") / "git-listener.toml"


@dataclass(slots=True)
class ListenerConfig:
    """Configuration for a repository's git-listener instance."""

    command: str = ""
    cwd: str = "."
    interval: int = 15
    remote: str | None = None
    branch: str | None = None
    auto_restart: bool = False


def resolve_cwd(repo_root: Path, cwd_value: str) -> Path:
    """Resolve `cwd_value` against `repo_root` when relative."""
    candidate = Path(cwd_value.strip() or ".")
    if not candidate.is_absolute():
        candidate = repo_root / candidate
    return candidate.resolve()


def _toml_escape(value: str) -> str:
    """Escape a string for double-quoted TOML output."""
    return value.replace("\\", "\\\\").replace('"', '\\"')


def find_config_path(repo_root: Path) -> Path | None:
    """Return the active config file path if one exists."""
    root_cfg = repo_root / ROOT_CONFIG_NAME
    if root_cfg.is_file():
        return root_cfg
    git_cfg = repo_root / GIT_DIR_CONFIG_REL
    if git_cfg.is_file():
        return git_cfg
    return None


def load_config(repo_root: Path) -> tuple[ListenerConfig | None, Path | None]:
    """Load config from `.git-listener.toml` or `.git/git-listener.toml`."""
    cfg_path = find_config_path(repo_root)
    if cfg_path is None:
        return None, None

    with cfg_path.open("rb") as f:
        data = tomllib.load(f)

    interval = int(data.get("interval", 15))
    config = ListenerConfig(
        command=str(data.get("command", "")),
        cwd=str(data.get("cwd", ".")),
        interval=max(2, interval),
        remote=str(data["remote"]) if data.get("remote") else None,
        branch=str(data["branch"]) if data.get("branch") else None,
        auto_restart=bool(data.get("auto_restart", False)),
    )
    return config, cfg_path


def save_config(
    repo_root: Path,
    config: ListenerConfig,
    path: Path | None = None,
) -> Path:
    """Persist `config` as TOML (defaults to `.git/git-listener.toml`)."""
    target = path or (repo_root / GIT_DIR_CONFIG_REL)
    target.parent.mkdir(parents=True, exist_ok=True)

    lines = [
        "# git-listener configuration",
        f'command = "{_toml_escape(config.command)}"',
        f'cwd = "{_toml_escape(config.cwd)}"',
        f"interval = {max(2, int(config.interval))}",
        f"auto_restart = {'true' if config.auto_restart else 'false'}",
    ]
    if config.remote:
        lines.append(f'remote = "{_toml_escape(config.remote)}"')
    if config.branch:
        lines.append(f'branch = "{_toml_escape(config.branch)}"')

    target.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return target


def prompt_initial_config(
    repo_root: Path,
    console: Console | None = None,
) -> ListenerConfig:
    """Run interactive first-time setup to configure command, path, and interval."""
    con = console or Console()
    con.print(
        Panel.fit(
            f"[bold cyan]git-listener[/bold cyan] setup for [bold]{repo_root.name}[/bold]\n"
            f"[dim]Repository: {repo_root}[/dim]",
            border_style="cyan",
        )
    )

    wants_cmd = Confirm.ask(
        "Do you want to run a command or script automatically after each pull?",
        default=True,
        console=con,
    )

    command = ""
    cwd = "."
    if wants_cmd:
        command = Prompt.ask(
            "Command to run (e.g. [green]python main.py[/green] or [green]npm run build[/green])",
            console=con,
        ).strip()

        if command:
            while True:
                cwd = Prompt.ask(
                    "Directory to run the command in (relative to repo root or absolute)",
                    default=".",
                    console=con,
                ).strip() or "."
                resolved = resolve_cwd(repo_root, cwd)
                if resolved.is_dir():
                    break
                con.print(f"[red]Directory not found:[/red] {resolved}")

    while True:
        interval = IntPrompt.ask(
            "Poll interval in seconds",
            default=15,
            console=con,
        )
        if interval >= 2:
            break
        con.print("[yellow]Interval must be at least 2 seconds.[/yellow]")

    auto_restart = False
    if command:
        auto_restart = Confirm.ask(
            "Auto-disband a running task on new push without asking for approval?",
            default=False,
            console=con,
        )

    config = ListenerConfig(
        command=command,
        cwd=cwd,
        interval=interval,
        auto_restart=auto_restart,
    )
    saved_to = save_config(repo_root, config)
    con.print(f"[green]✓ Saved configuration to[/green] [dim]{saved_to}[/dim]\n")
    return config
