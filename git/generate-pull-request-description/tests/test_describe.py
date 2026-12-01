import fcntl
import itertools
import json
import os
from pathlib import Path
import pty
import select
import shlex
import shutil
import struct
import subprocess
import sys
import tempfile
import termios
import time
import unittest


class DescribeTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name).resolve()
        self.tool = self.root / "tool"
        self.tool.mkdir()
        source = Path(__file__).resolve().parents[1]
        for name in ("describe.sh", "repo_config.py"):
            shutil.copy2(source / name, self.tool / name)
        python = self.tool / ".venv" / "bin" / "python"
        python.parent.mkdir(parents=True)
        # Stub the OpenAI dependency check and generator; never call the API.
        python.write_text(
            '#!/bin/bash\nif [ "$1" = "-c" ]; then exit 0; fi\n'
            f'exec {shlex.quote(sys.executable)} "$@"\n'
        )
        python.chmod(0o755)
        (self.tool / "generate_pr.py").write_text(
            "import json, os, sys\n"
            "print(json.dumps({'ticket': sys.argv[2], 'diff': sys.stdin.read(), "
            "'model': os.environ['OPENAI_MODEL'], 'repo': os.getcwd()}))\n"
        )
        self.config_home = self.root / "config"
        self.config = self.config_home / "generate-pull-request-description" / "repos.json"
        self.env = {
            **os.environ,
            "XDG_CONFIG_HOME": str(self.config_home),
            "OPENAI_API_KEY": "test-key-not-sent",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
        }
        self.repo = self.make_repo("repo with spaces")

    def git(self, repo, *args):
        return subprocess.run(
            ["git", "-C", str(repo), *args], env=self.env,
            check=True, capture_output=True, text=True,
        )

    def make_repo(self, name):
        repo = self.root / name
        repo.mkdir()
        self.git(repo, "init", "-q")
        self.git(repo, "checkout", "-q", "-b", "main")
        self.git(repo, "config", "user.name", "Test")
        self.git(repo, "config", "user.email", "test@example.invalid")
        self.git(repo, "config", "commit.gpgsign", "false")
        (repo / "file.txt").write_text("before\n")
        self.git(repo, "add", "file.txt")
        self.git(repo, "commit", "-qm", "Initial")
        self.git(repo, "checkout", "-qb", "chore/A20-195")
        (repo / "file.txt").write_text("after\n")
        self.git(repo, "commit", "-qam", "Change")
        return repo

    def run_script(self, *args, input=""):
        return subprocess.run(
            ["bash", str(self.tool / "describe.sh"), *map(str, args)],
            cwd=self.root, env=self.env, input=input, text=True, capture_output=True,
        )

    def assert_generated(self, result, repo=None, model="gpt-4o-mini"):
        self.assertEqual(result.returncode, 0, result.stderr)
        output = json.loads(result.stdout)
        self.assertEqual(output["repo"], str(repo or self.repo))
        self.assertEqual(output["ticket"], "A20-195")
        self.assertEqual(output["model"], model)
        self.assertIn("+after", output["diff"])
        return output

    def save_first_repo(self):
        self.assert_generated(self.run_script(
            "--repo", self.repo, "--base", "main", "--branch", "chore/A20-195"
        ))

    def test_first_run_prompts_and_second_run_reuses_saved_base(self):
        result = self.run_script(input=f"{self.repo}\nmain\nchore/A20-195\n")
        self.assert_generated(result)
        self.assertEqual(json.loads(self.config.read_text()), {str(self.repo): "main"})
        result = self.run_script(input="bad\n7\n1\nchore/A20-195\n")
        self.assert_generated(result)
        self.assertIn("Choose a listed repository number or 0.", result.stderr)
        self.assertNotIn("Base branch (", result.stderr)
        self.assertNotIn("Repository path: ", result.stderr)

    def test_add_and_choose_another_repo(self):
        self.save_first_repo()
        second = self.make_repo("second")
        os.utime(self.repo, (1, 1))
        os.utime(second, (2, 2))
        result = self.run_script(input=f"0\n{second}\nmain\nchore/A20-195\n")
        self.assert_generated(result, repo=second)
        self.assertEqual(
            json.loads(self.config.read_text()), {str(self.repo): "main", str(second): "main"}
        )
        self.assert_generated(
            self.run_script(input="1\nchore/A20-195\n"), repo=second
        )

    def run_terminal_menu(self, keys):
        master, slave = pty.openpty()
        fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 30, 120, 0, 0))
        original = termios.tcgetattr(slave)
        process = subprocess.Popen(
            ["bash", str(self.tool / "describe.sh")],
            cwd=self.root, env={**self.env, "TERM": "xterm"},
            stdin=slave, stderr=slave, stdout=subprocess.PIPE, text=True,
        )
        captured = b""

        def read():
            # Answer cursor-position requests like a real terminal.
            data = os.read(master, 4096)
            if b"\x1b[6n" in data:
                os.write(master, b"\x1b[1;1R" * data.count(b"\x1b[6n"))
            return data

        try:
            deadline = time.monotonic() + 10
            while b"Repository:" not in captured:
                if time.monotonic() >= deadline:
                    self.fail(f"Menu not shown: {captured!r}")
                if select.select([master], [], [], 0.1)[0]:
                    captured += read()
            for key in keys:
                if isinstance(key, tuple):
                    marker, key = key
                    deadline = time.monotonic() + 10
                    while marker not in captured.rsplit(b"\x1b[?2004l", 1)[-1]:
                        if time.monotonic() >= deadline:
                            self.fail(f"{marker!r} not shown: {captured!r}")
                        if select.select([master], [], [], 0.05)[0]:
                            captured += read()
                os.write(master, key)
                pause = time.monotonic() + 0.3
                while time.monotonic() < pause:
                    if select.select([master], [], [], 0.05)[0]:
                        captured += read()
            deadline = time.monotonic() + 10
            while process.poll() is None:
                if select.select([master], [], [], 0.1)[0]:
                    captured += read()
                if time.monotonic() >= deadline:
                    self.fail(f"Menu did not finish: {captured!r}")
            stdout, _ = process.communicate(timeout=1)
            self.assertEqual(
                termios.tcgetattr(slave)[3] & (termios.ICANON | termios.ECHO),
                original[3] & (termios.ICANON | termios.ECHO),
            )
            while select.select([master], [], [], 0)[0]:
                captured += read()
            return subprocess.CompletedProcess(
                process.args, process.returncode, stdout, captured.decode()
            )
        finally:
            if process.poll() is None:
                process.kill()
                process.wait()
            process.stdout.close()
            os.close(slave)
            os.close(master)

    def test_terminal_arrows_select_repo_and_enter_uses_current_branch(self):
        self.save_first_repo()
        second = self.make_repo("second")
        os.utime(self.repo, (2, 2))
        os.utime(second, (1, 1))
        self.assert_generated(self.run_script(
            "--repo", second, "--base", "main", "--branch", "chore/A20-195"
        ), repo=second)
        self.assert_generated(self.run_terminal_menu([b"\x1b[B", b"\r", b"\r"]), repo=second)
        self.assert_generated(self.run_terminal_menu([b"\x1b[B", b"\x1b[A", b"\r", b"\r"]))
        self.assert_generated(self.run_terminal_menu([b"\r", b"\r"]))

    def test_terminal_can_add_repo_with_suggested_base(self):
        self.save_first_repo()
        second = self.make_repo("second")
        result = self.run_terminal_menu(
            [b"0", b"\r", (b"Repository path", str(second).encode()), b"\r",
             (b"Base branch", b"\r"), (b"Branch to describe", b"\r")]
        )
        self.assert_generated(result, repo=second)
        self.assertIn("Tab: complete", result.stderr)
        self.assertEqual(json.loads(self.config.read_text())[str(second)], "main")

    def test_terminal_number_shortcuts_and_invalid_branch_is_rejected(self):
        self.save_first_repo()
        self.assert_generated(self.run_terminal_menu([b"9", b"1", b"\r", b"\r"]))
        result = self.run_terminal_menu(
            [b"1", b"\r", b"\x15", b"nope", b"\r", b"\x15", b"chore/A20-195", b"\r"]
        )
        self.assert_generated(result)
        self.assertIn("is not a branch or commit", result.stderr)

    def test_terminal_ctrl_c_cancels_and_restores_terminal(self):
        self.save_first_repo()
        result = self.run_terminal_menu([b"\x03"])
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Cancelled.", result.stderr)

    def test_blank_branch_uses_selected_repos_current_branch(self):
        self.assert_generated(self.run_script(input=f"{self.repo}\nmain\n\n"))
        self.assert_generated(self.run_script(input="1\n\n"))
        self.git(self.repo, "checkout", "-qb", "chore/A20-196")
        result = self.run_script("--repo", self.repo, input="\n")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["ticket"], "A20-196")
        self.assertIn("Branch to describe [chore/A20-196]", result.stderr)

    def test_detached_head_requires_explicit_branch(self):
        self.git(self.repo, "checkout", "-q", "--detach")
        result = self.run_script(
            "--repo", self.repo, "--base", "main", input="\nchore/A20-195\n"
        )
        self.assert_generated(result)
        self.assertIn("detached HEAD", result.stderr)
        self.assertIn("A value is required.", result.stderr)
        result = self.run_script("--repo", self.repo)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Input ended.", result.stderr)
        self.assert_generated(self.run_script(
            "--repo", self.repo, "--branch", "chore/A20-195"
        ))

    def test_branch_eof_does_not_accept_default(self):
        result = self.run_script("--repo", self.repo, "--base", "main")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Input ended.", result.stderr)
        self.assertFalse(self.config.exists())

    def test_typed_or_explicit_branch_overrides_current_branch(self):
        self.git(self.repo, "checkout", "-q", "main")
        self.assert_generated(self.run_script(
            "--repo", self.repo, "--base", "main", input="chore/A20-195\n"
        ))
        self.assert_generated(self.run_script(
            "--repo", self.repo, "--branch", "chore/A20-195"
        ))

    def test_all_named_option_orders_and_model(self):
        pairs = [
            ("--repo", self.repo), ("--base", "main"),
            ("--branch", "chore/A20-195"), ("--model", "gpt-4o"),
        ]
        for permutation in itertools.permutations(pairs):
            with self.subTest(order=[pair[0] for pair in permutation]):
                args = [value for pair in permutation for value in pair]
                self.assert_generated(self.run_script(*args), model="gpt-4o")

    def test_explicit_base_updates_saved_base_and_legacy_syntax_works(self):
        self.save_first_repo()
        self.git(self.repo, "branch", "alternate-base", "main")
        self.assert_generated(self.run_script(
            "chore/A20-195", self.repo, "--base", "alternate-base"
        ))
        self.assertEqual(
            json.loads(self.config.read_text()), {str(self.repo): "alternate-base"}
        )
        self.assert_generated(self.run_script(
            "--repo", self.repo, "--branch", "chore/A20-195"
        ))

    def test_subdirectory_normalizes_to_saved_repo_root(self):
        self.save_first_repo()
        subdirectory = self.repo / "subdirectory"
        subdirectory.mkdir()
        self.assert_generated(self.run_script(
            "--repo", subdirectory, "--branch", "chore/A20-195"
        ))
        self.assertEqual(json.loads(self.config.read_text()), {str(self.repo): "main"})

    def test_invalid_repo_or_refs_are_not_saved(self):
        for repo, base, branch in (
            (self.root, "main", "chore/A20-195"),
            (self.repo, "missing", "chore/A20-195"),
            (self.repo, "main", "missing"),
        ):
            with self.subTest(repo=repo, base=base, branch=branch):
                result = self.run_script("--repo", repo, "--base", base, "--branch", branch)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("Repository settings error:", result.stderr)
                self.assertFalse(self.config.exists())
                self.assertEqual(result.stdout, "")

    def test_corrupt_config_is_reported_and_not_overwritten(self):
        self.config.parent.mkdir(parents=True)
        for content in ("not json", "[]", '{"repo": 123}'):
            self.config.write_text(content)
            result = self.run_script(
                "--repo", self.repo, "--base", "main", "--branch", "chore/A20-195"
            )
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("Repository settings error:", result.stderr)
            self.assertEqual(self.config.read_text(), content)

    def test_eof_reports_missing_input(self):
        for args in ((), ("--repo", self.repo, "--branch", "chore/A20-195")):
            result = self.run_script(*args)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("Input ended.", result.stderr)
            self.assertFalse(self.config.exists())

    def test_help_and_invalid_arguments(self):
        result = self.run_script("--help")
        self.assertEqual(result.returncode, 0)
        self.assertIn("saved per repository", result.stdout)
        for args, message in (
            (("--repo",), "Missing value for --repo"),
            (("--base", "--branch", "feature"), "Missing value for --base"),
            (("--unknown",), "Unknown option: --unknown"),
            (("branch", "repo", "extra"), "Unexpected argument: extra"),
        ):
            result = self.run_script(*args)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn(message, result.stderr)


if __name__ == "__main__":
    unittest.main()
