"""Configuration loading, saving, and interactive first-run onboarding."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
import tomllib

from rich.console import Console
from rich.panel import Panel
from rich.prompt import Confirm, IntPrompt, Prompt


ROOT_CONFIG_NAME = ".git-listener.toml"
GIT_DIR_CONFIG_REL = Path(".git") / "git-listener.toml"
PROMPTS_FILE_NAME = "AGENTS.md"


@dataclass(slots=True)
class ListenerConfig:
    """Configuration for a repository's git-listener instance."""

    command: str = ""
    commands: list[str] = field(default_factory=list)
    active_command_index: int = 0
    cwd: str = "."
    interval: int = 15
    remote: str | None = None
    branch: str | None = None
    auto_restart: bool = False

    def __post_init__(self) -> None:
        if not self.commands and self.command:
            self.commands = [self.command]
        elif self.commands:
            if 0 <= self.active_command_index < len(self.commands):
                self.command = self.commands[self.active_command_index]
            else:
                self.active_command_index = 0
                self.command = self.commands[0]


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
    raw_cmds = data.get("commands", [])
    commands = [str(c) for c in raw_cmds if str(c).strip()] if isinstance(raw_cmds, list) else []
    active_idx = int(data.get("active_command_index", 0))
    config = ListenerConfig(
        command=str(data.get("command", "")),
        commands=commands,
        active_command_index=active_idx,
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

    cmds = config.commands or ([config.command] if config.command else [])
    lines = [
        "# git-listener configuration",
        f'command = "{_toml_escape(config.command)}"',
        f"active_command_index = {max(0, int(config.active_command_index))}",
        f'cwd = "{_toml_escape(config.cwd)}"',
        f"interval = {max(2, int(config.interval))}",
        f"auto_restart = {'true' if config.auto_restart else 'false'}",
    ]
    if cmds:
        lines.append("commands = [")
        for c in cmds:
            lines.append(f'  "{_toml_escape(c)}",')
        lines.append("]")
    if config.remote:
        lines.append(f'remote = "{_toml_escape(config.remote)}"')
    if config.branch:
        lines.append(f'branch = "{_toml_escape(config.branch)}"')

    target.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return target


def build_prompts_markdown(repo_name: str, commands: list[str], cwd: str = ".") -> str:
    """Generate an `AGENTS.md` guide with `Run-Cmd:` commit trailer instructions."""
    cmd_bullets = (
        "\n".join(f"{i}. `{c}`" for i, c in enumerate(commands, start=1))
        if commands
        else "1. `(add your build/run commands here)`"
    )
    example_cmd = commands[0] if commands else "python main.py"
    return f"""# AGENTS.md — `{repo_name}`

This repository is monitored by **git-listener** (working directory: `{cwd}`).

## Commit Trailer Convention (`Run-Cmd:`)

When committing changes, add a `Run-Cmd:` git trailer at the end of the commit message (separated by a blank line) specifying the exact command `git-listener` should run to test or execute that commit.

Example commit message:

```text
feat: update server config

Run-Cmd: {example_cmd}
```

If no `Run-Cmd:` trailer is present, `git-listener` falls back to its currently toggled command.

## Available Run & Build Commands

{cmd_bullets}

---

## Prompts for AI Coding Assistants

- **Verify & Commit with `Run-Cmd:`**:
  > Check the files I modified in `{repo_name}`, pick the most appropriate command from `AGENTS.md` (or construct the exact command needed), run it in `{cwd}` to verify, and include `Run-Cmd: <command>` as a git trailer at the bottom of the commit message.
- **Register a New Command**:
  > Add the new command `<command>` to the "Available Run & Build Commands" list in `AGENTS.md` so future commits and `git-listener` users can use it.
"""


def ensure_prompts_file(
    repo_root: Path,
    commands: list[str],
    cwd: str = ".",
) -> tuple[Path, bool]:
    """Create `AGENTS.md` once if missing; returns `(path, created)`."""
    target = repo_root / PROMPTS_FILE_NAME
    if target.exists():
        return target, False
    target.write_text(
        build_prompts_markdown(repo_root.name, commands, cwd=cwd),
        encoding="utf-8",
    )
    return target, True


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

    commands: list[str] = []
    cwd = "."
    if wants_cmd:
        first_cmd = Prompt.ask(
            "Primary command to run (e.g. [green]python main.py[/green] or [green]npm run build[/green])",
            console=con,
        ).strip()
        if first_cmd:
            commands.append(first_cmd)
            while Confirm.ask(
                "Add another command to toggle between in the TUI?",
                default=False,
                console=con,
            ):
                extra = Prompt.ask("Additional command", console=con).strip()
                if extra and extra not in commands:
                    commands.append(extra)

            while True:
                cwd = Prompt.ask(
                    "Directory to run commands in (relative to repo root or absolute)",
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
    if commands:
        auto_restart = Confirm.ask(
            "Auto-disband a running task on new push without asking for approval?",
            default=False,
            console=con,
        )

    config = ListenerConfig(
        command=commands[0] if commands else "",
        commands=commands,
        active_command_index=0,
        cwd=cwd,
        interval=interval,
        auto_restart=auto_restart,
    )
    saved_to = save_config(repo_root, config)
    con.print(f"[green]✓ Saved configuration to[/green] [dim]{saved_to}[/dim]\n")
    return config
