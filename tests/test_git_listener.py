"""Integration tests for git-listener."""

from __future__ import annotations

from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest

from git_listener.cli import main as cli_main
from git_listener.config import (
    CommandEntry,
    ListenerConfig,
    PROMPTS_FILE_NAME,
    ensure_prompts_file,
    load_config,
    resolve_cwd,
    save_config,
)
from git_listener.git_ops import (
    commit_and_push_file,
    find_repo_root,
    get_commit_trailer,
    get_local_sha,
    get_remote_sha,
    get_tracking_info,
    list_remote_branches,
    pull_ff_only,
    switch_branch,
)
from git_listener.runner import ManagedProcess, _is_powershell_cmd
from git_listener.tui import MonitorState, MonitorUI, marquee_text


def _git(args: list[str], cwd: Path) -> str:
    res = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        check=True,
    )
    return res.stdout.strip()


class GitListenerTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name)
        self.bare = self.base / "remote.git"
        self.bare.mkdir()
        _git(["init", "--bare"], cwd=self.bare)

        # Seed initial commit from a producer clone
        self.producer = self.base / "producer"
        _git(["clone", str(self.bare), str(self.producer)], cwd=self.base)
        _git(["config", "user.name", "Test"], cwd=self.producer)
        _git(["config", "user.email", "test@example.com"], cwd=self.producer)
        (self.producer / "app.py").write_text("print('v1')\n", encoding="utf-8")
        _git(["add", "app.py"], cwd=self.producer)
        _git(["commit", "-m", "init"], cwd=self.producer)
        _git(["push", "-u", "origin", "HEAD"], cwd=self.producer)

        # Consumer clone (monitored by git-listener)
        self.consumer = self.base / "consumer"
        _git(["clone", str(self.bare), str(self.consumer)], cwd=self.base)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_repo_discovery_and_remote_change_detection(self) -> None:
        root = find_repo_root(self.consumer)
        self.assertEqual(root, self.consumer.resolve())

        tracking = get_tracking_info(root)
        self.assertEqual(tracking.remote, "origin")

        local_before = get_local_sha(root)
        remote_before = get_remote_sha(root, tracking.remote, tracking.branch)
        self.assertEqual(local_before, remote_before)

        # Push a new commit from producer
        (self.producer / "app.py").write_text("print('v2')\n", encoding="utf-8")
        _git(["add", "app.py"], cwd=self.producer)
        _git(["commit", "-m", "update to v2"], cwd=self.producer)
        _git(["push"], cwd=self.producer)

        remote_after = get_remote_sha(root, tracking.remote, tracking.branch)
        self.assertIsNotNone(remote_after)
        self.assertNotEqual(local_before, remote_after)

        pull_res = pull_ff_only(root, tracking.remote, tracking.branch)
        self.assertTrue(pull_res.success)
        self.assertEqual(pull_res.new_sha, remote_after)
        self.assertIn("v2", (self.consumer / "app.py").read_text(encoding="utf-8"))

    def test_pull_ff_only_protects_dirty_working_tree(self) -> None:
        tracking = get_tracking_info(self.consumer)

        # Producer updates app.py
        (self.producer / "app.py").write_text("print('remote v2')\n", encoding="utf-8")
        _git(["add", "app.py"], cwd=self.producer)
        _git(["commit", "-m", "remote edit"], cwd=self.producer)
        _git(["push"], cwd=self.producer)

        # Consumer has uncommitted local edit on app.py
        (self.consumer / "app.py").write_text("print('local wip')\n", encoding="utf-8")

        pull_res = pull_ff_only(self.consumer, tracking.remote, tracking.branch)
        self.assertFalse(pull_res.success)
        self.assertIn("local wip", (self.consumer / "app.py").read_text(encoding="utf-8"))

    def test_config_roundtrip_and_cwd_resolution(self) -> None:
        sub = self.consumer / "scripts"
        sub.mkdir()
        cfg = ListenerConfig(
            command="python main.py",
            cwd="scripts",
            interval=10,
            auto_restart=True,
        )
        saved = save_config(self.consumer, cfg)
        self.assertEqual(saved, self.consumer / ".git" / "git-listener.toml")

        loaded, path = load_config(self.consumer)
        self.assertEqual(path, saved)
        assert loaded is not None
        self.assertEqual(loaded.command, "python main.py")
        self.assertEqual(loaded.cwd, "scripts")
        self.assertEqual(loaded.interval, 10)
        self.assertTrue(loaded.auto_restart)
        self.assertEqual(resolve_cwd(self.consumer, loaded.cwd), sub.resolve())

    def test_managed_process_streaming_and_graceful_stop(self) -> None:
        cmd = f'"{sys.executable}" -c "import sys, time; print(\'hello-stream\', flush=True); time.sleep(30)"'
        proc = ManagedProcess(cmd, self.consumer)
        try:
            self.assertTrue(proc.is_running())
            deadline = time.monotonic() + 5.0
            collected: list[str] = []
            while time.monotonic() < deadline:
                collected.extend(proc.drain_output())
                if any("hello-stream" in line for line in collected):
                    break
                time.sleep(0.05)
            self.assertTrue(any("hello-stream" in line for line in collected))
        finally:
            proc.stop_gracefully(timeout=2.0)

        self.assertFalse(proc.is_running())

    def test_cli_once_pulls_and_runs_command_in_cwd(self) -> None:
        sub = self.consumer / "runner_dir"
        sub.mkdir()
        marker = sub / "ran.txt"

        (self.producer / "app.py").write_text("print('v3')\n", encoding="utf-8")
        _git(["add", "app.py"], cwd=self.producer)
        _git(["commit", "-m", "v3"], cwd=self.producer)
        _git(["push"], cwd=self.producer)

        old_cwd = Path.cwd()
        try:
            import os

            os.chdir(self.consumer)
            code = cli_main(
                [
                    "--once",
                    "--cmd",
                    f'"{sys.executable}" -c "open(\'ran.txt\', \'w\').write(\'ok\')"',
                    "--cwd",
                    "runner_dir",
                ]
            )
            self.assertEqual(code, 0)
            self.assertTrue(marker.is_file())
            self.assertEqual(marker.read_text(encoding="utf-8"), "ok")
        finally:
            os.chdir(old_cwd)

    def test_list_remote_branches_and_switch_branch(self) -> None:
        _git(["checkout", "-b", "feature/demo"], cwd=self.producer)
        (self.producer / "feature.txt").write_text("from feature\n", encoding="utf-8")
        _git(["add", "feature.txt"], cwd=self.producer)
        _git(["commit", "-m", "add feature"], cwd=self.producer)
        _git(["push", "-u", "origin", "feature/demo"], cwd=self.producer)

        branches = list_remote_branches(self.consumer, "origin")
        self.assertIn("feature/demo", branches)

        res = switch_branch(self.consumer, "origin", "feature/demo")
        self.assertTrue(res.success)
        self.assertTrue((self.consumer / "feature.txt").is_file())
        self.assertIn("add feature", res.commit_summary)

    def test_marquee_text_sliding(self) -> None:
        self.assertEqual(marquee_text("short msg", 20, tick=5), "short msg")
        long_msg = "abc1234 feat: very long commit message that should slide smoothly"
        frame0 = marquee_text(long_msg, 16, tick=0, speed=1)
        frame1 = marquee_text(long_msg, 16, tick=1, speed=1)
        self.assertEqual(len(frame0), 16)
        self.assertEqual(len(frame1), 16)
        self.assertNotEqual(frame0, frame1)
        self.assertEqual(frame0[1:], frame1[:-1])

    def test_multi_command_config_and_prompts_push(self) -> None:
        cfg = ListenerConfig(
            commands=["python main.py", "python main.py --dev", "pytest -v"],
            active_command_index=1,
            cwd=".",
            interval=12,
        )
        self.assertEqual(cfg.command, "python main.py --dev")
        save_config(self.consumer, cfg)
        loaded, _ = load_config(self.consumer)
        assert loaded is not None
        self.assertEqual(loaded.commands, ["python main.py", "python main.py --dev", "pytest -v"])
        self.assertEqual(loaded.active_command_index, 1)
        self.assertEqual(loaded.command, "python main.py --dev")

        _git(["config", "user.name", "Consumer"], cwd=self.consumer)
        _git(["config", "user.email", "consumer@example.com"], cwd=self.consumer)
        tracking = get_tracking_info(self.consumer)

        prompts_path, created = ensure_prompts_file(self.consumer, loaded.commands)
        self.assertTrue(created)
        self.assertEqual(prompts_path.name, PROMPTS_FILE_NAME)
        self.assertEqual(PROMPTS_FILE_NAME, "AGENTS.md")
        content = prompts_path.read_text(encoding="utf-8")
        self.assertIn("python main.py --dev", content)
        self.assertIn("Run-Cmd:", content)

        ok, msg = commit_and_push_file(self.consumer, prompts_path, tracking.remote, tracking.branch)
        self.assertTrue(ok, msg)

        # Second call should be a no-op
        _, created_again = ensure_prompts_file(self.consumer, loaded.commands)
        self.assertFalse(created_again)

    def test_commit_trailer_run_cmd_overrides_command(self) -> None:
        marker = self.consumer / "trailer_ran.txt"
        (self.producer / "app.py").write_text("print('trailer')\n", encoding="utf-8")
        _git(["add", "app.py"], cwd=self.producer)
        trailer_cmd = f'"{sys.executable}" -c "open(\'trailer_ran.txt\', \'w\').write(\'from-trailer\')"'
        _git(
            ["commit", "-m", f"feat: test trailer\n\nRun-Cmd: {trailer_cmd}"],
            cwd=self.producer,
        )
        _git(["push"], cwd=self.producer)

        tracking = get_tracking_info(self.consumer)
        pull_res = pull_ff_only(self.consumer, tracking.remote, tracking.branch)
        self.assertTrue(pull_res.success)
        self.assertEqual(pull_res.run_cmd, trailer_cmd)
        self.assertEqual(get_commit_trailer(self.consumer, "Run-Cmd"), trailer_cmd)

        # Verify --once uses the Run-Cmd trailer even when --cmd is different
        (self.producer / "app.py").write_text("print('trailer2')\n", encoding="utf-8")
        _git(["add", "app.py"], cwd=self.producer)
        _git(
            ["commit", "-m", f"feat: test trailer 2\n\nRun-Cmd: {trailer_cmd}"],
            cwd=self.producer,
        )
        _git(["push"], cwd=self.producer)

        import os

        old_cwd = Path.cwd()
        try:
            os.chdir(self.consumer)
            code = cli_main(["--once", "--cmd", "echo should-not-run"])
            self.assertEqual(code, 0)
            self.assertTrue(marker.is_file())
            self.assertEqual(marker.read_text(encoding="utf-8"), "from-trailer")
        finally:
            os.chdir(old_cwd)

    def test_tui_log_scrolling_and_perf_meters(self) -> None:
        state = MonitorState(
            repo_name="demo",
            repo_root=self.consumer,
            remote="origin",
            branch="main",
            local_sha="a" * 40,
            remote_sha="a" * 40,
            command="echo hi",
            cwd=self.consumer,
            interval=15,
            cpu_percent=42.0,
            ram_percent=85.0,
        )
        ui = MonitorUI(state)
        for i in range(30):
            ui.add_cmd_output(f"line-{i}")
        self.assertEqual(state.log_scroll_offset, 0)

        ui.scroll_logs(5)
        self.assertEqual(state.log_scroll_offset, 5)
        # Adding new output keeps viewport anchored while scrolled up
        ui.add_cmd_output("line-30")
        self.assertEqual(state.log_scroll_offset, 6)

        ui.scroll_to_bottom()
        self.assertEqual(state.log_scroll_offset, 0)

        low_cells = ui._meter_column(10.0, height=3)
        high_cells = ui._meter_column(95.0, height=3)
        self.assertEqual(len(low_cells), 3)
        self.assertEqual(high_cells[0][1], "red")

    def test_procedures_config_execution_and_tui_subtree(self) -> None:
        cfg = ListenerConfig(
            commands=[
                "echo single",
                {"name": "Build & Run", "steps": [
                    f'"{sys.executable}" -c "open(\'step1.txt\', \'w\').write(\'1\')"',
                    f'"{sys.executable}" -c "open(\'step2.txt\', \'w\').write(open(\'step1.txt\').read() + \'2\')"',
                ]},
                {"Quick": ["echo a", "echo b"]},
            ],
            active_command_index=1,
            cwd=".",
        )
        self.assertEqual(cfg.command, "Build & Run")
        self.assertTrue(cfg.entries[1].is_procedure)
        self.assertEqual(len(cfg.active_steps()), 2)

        save_config(self.consumer, cfg)
        loaded, _ = load_config(self.consumer)
        assert loaded is not None
        self.assertEqual(loaded.command, "Build & Run")
        self.assertEqual(len(loaded.entries), 3)
        self.assertEqual(loaded.entries[2].name, "Quick")

        # Execute the 2-step procedure sequentially
        proc = ManagedProcess(loaded.active_steps(), self.consumer)
        deadline = time.monotonic() + 10.0
        while proc.is_running() and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertEqual(proc.exit_code(), 0)
        self.assertEqual((self.consumer / "step2.txt").read_text(encoding="utf-8"), "12")

        # Verify AGENTS.md includes procedure steps
        prompts_path, created = ensure_prompts_file(self.consumer, loaded.entries)
        self.assertTrue(created)
        md = prompts_path.read_text(encoding="utf-8")
        self.assertIn("Procedure: Build & Run", md)
        self.assertIn("Step 1:", md)

        # Verify TUI command picker renders expanded subtree
        state = MonitorState(
            repo_name="demo",
            repo_root=self.consumer,
            remote="origin",
            branch="main",
            local_sha="a" * 40,
            remote_sha="a" * 40,
            command=loaded.command,
            cwd=self.consumer,
            interval=15,
            available_commands=loaded.entries,
            selected_cmd_idx=1,
            expanded_cmd_indices={1},
        )
        ui = MonitorUI(state)
        panel, box_size = ui._build_command_picker()
        self.assertGreater(box_size, 6)
        self.assertIsNotNone(panel)

    def test_powershell_cmd_detection_and_execution(self) -> None:
        self.assertTrue(_is_powershell_cmd('Invoke-RestMethod -Uri "http://192.168.137.1:8000/health"'))
        self.assertFalse(_is_powershell_cmd("python main.py ingest"))
        if sys.platform == "win32":
            proc = ManagedProcess('Write-Output "ps-ok"', self.consumer)
            deadline = time.monotonic() + 10.0
            while proc.is_running() and time.monotonic() < deadline:
                time.sleep(0.05)
            out = "\n".join(proc.drain_output())
            self.assertEqual(proc.exit_code(), 0)
            self.assertIn("ps-ok", out)


if __name__ == "__main__":
    unittest.main()
