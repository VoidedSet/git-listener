"""Git repository discovery, remote polling, and safe fast-forward pulls."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import subprocess


class GitError(RuntimeError):
    """Raised when a git command fails or the folder is not a valid git repo."""


@dataclass(frozen=True, slots=True)
class TrackingInfo:
    """Resolved local branch and remote tracking target."""

    repo_root: Path
    remote: str
    branch: str


@dataclass(frozen=True, slots=True)
class PullResult:
    """Outcome of a fast-forward pull attempt."""

    success: bool
    message: str
    old_sha: str
    new_sha: str
    commit_summary: str = ""
    run_cmd: str | None = None


def _run_git(
    args: list[str],
    cwd: Path,
    timeout: float = 30.0,
) -> subprocess.CompletedProcess[str]:
    """Execute a git command with UTF-8 output and no interactive credential prompts."""
    env_overrides = {"GIT_TERMINAL_PROMPT": "0"}
    import os

    env = {**os.environ, **env_overrides}
    try:
        return subprocess.run(
            ["git", *args],
            cwd=str(cwd),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            env=env,
        )
    except FileNotFoundError as exc:
        raise GitError("`git` executable not found in PATH.") from exc
    except subprocess.TimeoutExpired as exc:
        raise GitError(f"git {' '.join(args)} timed out after {timeout:.0f}s.") from exc


def find_repo_root(start_path: Path | None = None) -> Path:
    """Locate the repository root containing `.git` from `start_path`."""
    cwd = (start_path or Path.cwd()).resolve()
    result = _run_git(["rev-parse", "--show-toplevel"], cwd=cwd)
    if result.returncode != 0:
        detail = result.stderr.strip() or "Not inside a git repository."
        raise GitError(detail)
    return Path(result.stdout.strip()).resolve()


def get_tracking_info(
    repo_root: Path,
    remote_override: str | None = None,
    branch_override: str | None = None,
) -> TrackingInfo:
    """Resolve the remote and branch to monitor for `repo_root`."""
    remote = remote_override
    branch = branch_override

    if not remote or not branch:
        upstream = _run_git(
            ["rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}"],
            cwd=repo_root,
        )
        if upstream.returncode == 0 and "/" in upstream.stdout.strip():
            up_remote, up_branch = upstream.stdout.strip().split("/", 1)
            remote = remote or up_remote
            branch = branch or up_branch

    if not branch:
        head_branch = _run_git(["rev-parse", "--abbrev-ref", "HEAD"], cwd=repo_root)
        if head_branch.returncode != 0 or head_branch.stdout.strip() == "HEAD":
            raise GitError(
                "Repository is in detached HEAD state. Pass --branch to specify a branch."
            )
        branch = head_branch.stdout.strip()

    if not remote:
        remotes = _run_git(["remote"], cwd=repo_root)
        remote_list = [r.strip() for r in remotes.stdout.splitlines() if r.strip()]
        if not remote_list:
            raise GitError("No git remotes configured in this repository.")
        remote = "origin" if "origin" in remote_list else remote_list[0]

    return TrackingInfo(repo_root=repo_root, remote=remote, branch=branch)


def get_local_sha(repo_root: Path) -> str:
    """Return the current HEAD commit SHA."""
    result = _run_git(["rev-parse", "HEAD"], cwd=repo_root)
    if result.returncode != 0:
        raise GitError(result.stderr.strip() or "Unable to read local HEAD SHA.")
    return result.stdout.strip()


def get_remote_sha(repo_root: Path, remote: str, branch: str) -> str | None:
    """Query the remote ref SHA via `git ls-remote` without downloading objects."""
    result = _run_git(
        ["ls-remote", remote, f"refs/heads/{branch}"],
        cwd=repo_root,
        timeout=20.0,
    )
    if result.returncode != 0:
        detail = result.stderr.strip() or f"Failed to query remote '{remote}'."
        raise GitError(detail)

    for line in result.stdout.splitlines():
        parts = line.strip().split()
        if len(parts) >= 2 and parts[1] == f"refs/heads/{branch}":
            return parts[0]
    return None


def get_commit_summary(repo_root: Path, sha: str = "HEAD") -> str:
    """Return a short one-line commit summary for `sha`."""
    result = _run_git(["log", "-1", "--oneline", sha], cwd=repo_root)
    if result.returncode == 0:
        return result.stdout.strip()
    return sha[:7]


def get_commit_trailer(
    repo_root: Path,
    key: str = "Run-Cmd",
    sha: str = "HEAD",
) -> str | None:
    """Return the last value for git commit trailer `key` on `sha`, or None."""
    result = _run_git(
        ["log", "-1", f"--format=%(trailers:key={key},valueonly)", sha],
        cwd=repo_root,
    )
    if result.returncode != 0:
        return None
    lines = [ln.strip() for ln in result.stdout.splitlines() if ln.strip()]
    return lines[-1] if lines else None


def pull_ff_only(repo_root: Path, remote: str, branch: str) -> PullResult:
    """Safely fast-forward pull from `remote/branch` without overwriting local work."""
    old_sha = get_local_sha(repo_root)
    result = _run_git(["pull", "--ff-only", remote, branch], cwd=repo_root, timeout=60.0)
    if result.returncode != 0:
        err = result.stderr.strip() or result.stdout.strip() or "git pull --ff-only failed."
        return PullResult(
            success=False,
            message=err,
            old_sha=old_sha,
            new_sha=old_sha,
        )

    new_sha = get_local_sha(repo_root)
    summary = get_commit_summary(repo_root, new_sha)
    run_cmd = get_commit_trailer(repo_root, "Run-Cmd", new_sha)
    out = result.stdout.strip() or "Already up to date."
    return PullResult(
        success=True,
        message=out,
        old_sha=old_sha,
        new_sha=new_sha,
        commit_summary=summary,
        run_cmd=run_cmd,
    )


def list_remote_branches(repo_root: Path, remote: str) -> list[str]:
    """Return sorted branch names available on `remote`."""
    result = _run_git(["ls-remote", "--heads", remote], cwd=repo_root, timeout=20.0)
    if result.returncode != 0:
        detail = result.stderr.strip() or f"Failed to list branches on '{remote}'."
        raise GitError(detail)

    branches: list[str] = []
    prefix = "refs/heads/"
    for line in result.stdout.splitlines():
        parts = line.strip().split()
        if len(parts) >= 2 and parts[1].startswith(prefix):
            branches.append(parts[1][len(prefix) :])
    return sorted(set(branches))


def switch_branch(repo_root: Path, remote: str, branch: str) -> PullResult:
    """Switch to `branch` (creating a tracking branch if needed) and fast-forward pull."""
    old_sha = get_local_sha(repo_root)

    fetch_res = _run_git(["fetch", remote, branch], cwd=repo_root, timeout=60.0)
    if fetch_res.returncode != 0:
        err = fetch_res.stderr.strip() or f"Failed to fetch {remote}/{branch}."
        return PullResult(success=False, message=err, old_sha=old_sha, new_sha=old_sha)

    has_local = _run_git(
        ["show-ref", "--verify", "--quiet", f"refs/heads/{branch}"],
        cwd=repo_root,
    )
    if has_local.returncode == 0:
        co_res = _run_git(["checkout", branch], cwd=repo_root)
    else:
        co_res = _run_git(
            ["checkout", "-b", branch, f"{remote}/{branch}"],
            cwd=repo_root,
        )

    if co_res.returncode != 0:
        err = co_res.stderr.strip() or co_res.stdout.strip() or f"Failed to checkout '{branch}'."
        return PullResult(success=False, message=err, old_sha=old_sha, new_sha=old_sha)

    return pull_ff_only(repo_root, remote, branch)


def commit_and_push_file(
    repo_root: Path,
    file_path: Path,
    remote: str,
    branch: str,
    message: str = "chore: add AGENTS.md for git-listener",
) -> tuple[bool, str]:
    """Stage `file_path`, commit if changed, and push to `remote/branch`."""
    rel = file_path.resolve().relative_to(repo_root.resolve())
    add_res = _run_git(["add", str(rel)], cwd=repo_root)
    if add_res.returncode != 0:
        return False, add_res.stderr.strip() or f"Failed to stage {rel}."

    diff_res = _run_git(["diff", "--cached", "--quiet", "--", str(rel)], cwd=repo_root)
    if diff_res.returncode == 0:
        return True, f"{rel} already committed."

    commit_res = _run_git(["commit", "-m", message, "--", str(rel)], cwd=repo_root)
    if commit_res.returncode != 0:
        return False, commit_res.stderr.strip() or commit_res.stdout.strip() or "git commit failed."

    push_res = _run_git(["push", remote, branch], cwd=repo_root, timeout=60.0)
    if push_res.returncode != 0:
        err = push_res.stderr.strip() or push_res.stdout.strip() or "git push failed."
        return False, f"Committed {rel}, but push failed: {err}"

    return True, f"Committed & pushed {rel} to {remote}/{branch}."
