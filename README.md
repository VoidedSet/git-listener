# git-listener

A lightweight, cross-platform (**Windows & Linux/macOS**) CLI & TUI console monitor that connects to a repository's `.git` folder, watches the remote for new pushes, safely pulls updates, and executes custom commands with live merged output right in the same terminal.

## Features

- **Automatic `.git` discovery**: Run `git-listener` inside any git repository folder—no webhooks or port forwarding required.
- **Interactive first-run setup**: Automatically asks what command/script to run after a pull (e.g., `python main.py`, `npm run build`), which folder to run it in, and how often to poll.
- **Animated Rich TUI Monitor**:
  - Live header showing repository, tracked `remote/branch`, local vs. remote commit SHAs, animated spinner, and countdown to the next check.
  - **Merged live output**: `Pull successful` events, task start/exit status, and live `stdout`/`stderr` from your running command appear together in the same scrolling log panel.
- **Safe Active-Task Approval**: If a new remote push arrives while your previous command is still running (e.g., a dev server or long build), the TUI alerts you and asks for approval (`[Y/n]`) to safely disband the active process tree before pulling and restarting.
  - Pass `--auto-restart` (or set `auto_restart = true`) for unattended restarts.
- **Safe Fast-Forward Pulls**: Uses `git pull --ff-only` so uncommitted local work is never overwritten.

---

## Installation

Requires **Python 3.12+** and **Git** in your `PATH`.

### Windows (PowerShell)

```powershell
git clone https://github.com/your-org/git-listener.git
cd git-listener
pip install -e .
```

### Linux / macOS (Bash / Zsh)

```bash
git clone https://github.com/your-org/git-listener.git
cd git-listener
python3 -m pip install -e .
```

> **Tip**: You can also install globally into an isolated environment using `pipx install .` on both Windows and Linux.

---

## Usage

Navigate to any git repository and run:

```bash
git-listener
```

On the first run in a repository, `git-listener` walks you through a quick setup and saves your settings to `.git/git-listener.toml` (so `git status` stays clean).

### Common Commands & Flags

| Command | Description |
| --- | --- |
| `git-listener` | Start the TUI console monitor (runs setup if not yet configured). |
| `git-listener init` | Re-run the interactive setup wizard for the current repository. |
| `git-listener status` | Show repository, tracked remote/branch, SHAs, and active config. |
| `git-listener --cmd "python main.py"` | Override the command to run after each pull. |
| `git-listener --cwd ./app` | Run the command inside `./app` instead of the repo root. |
| `git-listener --interval 10` | Poll the remote every 10 seconds (minimum 2s). |
| `git-listener --auto-restart` | Automatically disband an active task on new push without prompting. |
| `git-listener --once` | Check once, pull + run command if behind, and exit. |

### TUI Keyboard Shortcuts

- `r` — Refresh remote (pull if behind) and run the active command immediately
- `b` — Switch remote branch to pull from (`↑/↓` or `w/s` to navigate, `Enter` to switch, `Esc` to cancel)
- `m` — Switch active command or procedure (`↑/↓` or `w/s`, `Enter` to expand a procedure subtree / `Enter` again to activate)
- `↑` / `↓` / `PgUp` / `PgDn` / `End` — Scroll through log & command output history
- `k` — Stop the currently running task
- `c` — Clear the log panel
- `q` — Gracefully stop any active task and quit
- `y` / `Enter` — Approve disbanding the active task when a new push arrives
- `n` — Decline restart and keep the current task running

### Commit Trailer Overrides (`Run-Cmd:`) & `AGENTS.md`

When a pulled commit includes a `Run-Cmd:` trailer in its commit message, `git-listener` automatically runs that command for the commit without needing `.toml` changes:

```text
feat: add new worker mode

Run-Cmd: python main.py --worker
```

During initial setup, `git-listener` can also create and push `AGENTS.md` once so AI coding assistants know the `Run-Cmd:` convention and your repository's available commands.

---

## Configuration File

By default, settings are saved in `.git/git-listener.toml`. If you want to share configuration with your team, you can create a `.git-listener.toml` in the repository root (which takes precedence):

```toml
command = "python main.py"
cwd = "."
interval = 15
auto_restart = false
commands = [
  "python main.py",
  { name = "Full Build & Test", steps = ["npm install", "npm run build", "pytest -v"] },
]
# remote = "origin"
# branch = "main"
```

---

## Running Tests

```bash
python -m unittest discover -s tests -v
```
