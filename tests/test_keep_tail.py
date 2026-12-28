"""Tests for keep-tail mode: a failed command keeps the end of its output. Run: python -m unittest"""
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import output_cap as oc  # noqa: E402

CHILD = """import sys
for i in range(int(sys.argv[1])):
    print("line %05d abcdefghij" % i)
if sys.argv[2] == "1":
    raise RuntimeError("THE REAL END")
print("THE REAL END", file=sys.stderr)
sys.exit(int(sys.argv[2]))
"""


def find_bash():
    """Git Bash on Windows: the bash.exe in System32 is WSL, another machine."""
    if os.name != "nt":
        return shutil.which("bash")
    git = shutil.which("git")
    for parent in Path(git).resolve().parents if git else ():
        if parent.joinpath("bin", "bash.exe").is_file():
            return str(parent.joinpath("bin", "bash.exe"))
    return None


BASH = find_bash()


class KeepTailTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        env = mock.patch.dict(os.environ, OUTPUT_CAP_DIR=str(self.dir / "raw"), OUTPUT_CAP_KEEP_TAIL="1")
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("OUTPUT_CAP_CHARS", None)

    def rewrite(self, cmd, tool="Bash", **extra):
        out = oc.decide({"hook_event_name": "PreToolUse", "tool_name": tool, "tool_input": dict(extra, command=cmd)})
        return out and out["hookSpecificOutput"]

    def copy(self, data):
        dst = io.BytesIO()
        oc.keep_tail(io.BufferedReader(io.BytesIO(data)), dst)
        return dst.getvalue()

    def test_off_by_default(self):
        for value in ("", "0", "false"):
            os.environ["OUTPUT_CAP_KEEP_TAIL"] = value
            self.assertIsNone(self.rewrite("pytest -q"), value)
        del os.environ["OUTPUT_CAP_KEEP_TAIL"]
        self.assertIsNone(self.rewrite("pytest -q"))

    def test_never_decides_the_permission_and_keeps_the_other_fields(self):
        out = self.rewrite("pytest -q", timeout=600000, description="tests")
        self.assertEqual(set(out), {"hookEventName", "updatedInput"})
        self.assertEqual((out["updatedInput"]["timeout"], out["updatedInput"]["description"]), (600000, "tests"))

    def test_rewrites_one_test_or_build_command(self):
        pipe = " 2>&1 | " + oc.tail_command()
        for cmd, body in {
            "pytest -q": "pytest -q",
            "npm test 2>&1": "npm test",
            "CI=1 npx vitest run": "CI=1 npx vitest run",
            "cd api && cargo test": "cd api && cargo test",
            "cd \"my app\" && make": "cd \"my app\" && make",
            "python -c \"print(1); print('a|b')\"": "python -c \"print(1); print('a|b')\"",
        }.items():
            self.assertEqual(self.rewrite(cmd)["updatedInput"]["command"], "set -o pipefail; " + body + pipe)

    def test_leaves_everything_else_alone(self):
        for cmd in ("ls -la", "git status", "makefile-lint", "pytest | tail -5", "pytest > log", "pytest; ls", "pytest &",
                    "pytest && npm test", "npm test || true", "python - <<'EOF'\nprint(1)\nEOF", "pytest\nls",
                    "python $(which x)", "python \"$(which x)\"", "python `x`", "python \"`x`\"", "python 'open",
                    "pytest # no-cap", "pytest \\\n -q", "cd $(x) && pytest", "(pytest)"):
            self.assertIsNone(self.rewrite(cmd), cmd)
        self.assertIsNone(self.rewrite(f'python show.py "{self.dir / "raw" / "x.txt"}"'))
        self.assertIsNone(self.rewrite("pytest", run_in_background=True))
        self.assertIsNone(self.rewrite("pytest", tool="PowerShell"))

    def test_short_output_is_byte_for_byte_the_same(self):
        for data in (b"", b"ok\n", b"\xff\x00\r\n", b"a" * 4001, "é".encode() * 4749, b"a" * oc.FAIL_LIMIT):
            self.assertEqual(self.copy(data), data)
        self.assertFalse((self.dir / "raw").exists())

    def test_long_output_keeps_head_path_and_tail(self):
        data = ("START" + "é" * 40000 + "THE REAL END").encode("utf-8")
        text = self.copy(data).decode("utf-8")  # strict: no cut inside a character
        self.assertTrue(text.startswith("START") and text.endswith("THE REAL END"))
        self.assertLess(len(text), 9500)
        saved = re.search(r"full output in (.+\.txt) - read", text).group(1)
        self.assertEqual(Path(saved).read_bytes(), data)
        self.assertIn("1 large outputs trimmed", oc.report())

    def test_just_over_the_limit_keeps_both_ends(self):
        data = bytes(range(33, 127)) * 102
        out = self.copy(data)
        self.assertTrue(out.startswith(data[:4000]) and out.endswith(data[-3000:]))

    def test_head_and_path_go_out_before_the_command_ends(self):
        """A command that times out never reaches the tail, so the rest cannot wait for the end."""
        dst, seen = io.BytesIO(), []

        class Slow:
            chunks = [b"a" * 5000, b"b" * 5000, b""]

            def read1(self, _):
                seen.append(dst.getvalue())
                return self.chunks.pop(0)

        oc.keep_tail(Slow(), dst)
        self.assertEqual(seen[1], b"a" * 4000)
        self.assertIn(b"full output in", seen[2])

    def test_no_place_to_save_still_shows_head_and_tail(self):
        (self.dir / "raw").write_text("a file, not a folder")
        out = self.copy(b"a" * 20000 + b"THE REAL END")
        self.assertIn(b"could not be saved", out)
        self.assertTrue(out.endswith(b"THE REAL END"))

    def test_tail_rules_cover_every_part_the_hook_adds(self):
        run = subprocess.run([sys.executable, str(ROOT / "output_cap.py"), "--tail-rules"], capture_output=True, text=True)
        before, after = json.loads("[" + run.stdout + "]")
        cmd = self.rewrite("pytest -q")["updatedInput"]["command"]
        self.assertEqual(cmd, before[5:-1] + "; pytest -q 2>&1 | " + after[5:-1])

    @unittest.skipUnless(BASH, "needs bash")
    def test_real_shell_keeps_the_exit_code_and_the_end(self):
        (self.dir / "my app").mkdir()
        (self.dir / "my app" / "child.py").write_text(CHILD)
        name = "python" if shutil.which("python") else "python3"
        for lines, code in ((6000, 1), (6000, 3), (6000, 0), (5, 7)):
            cmd = self.rewrite(f'cd "my app" && {name} child.py {lines} {code}')["updatedInput"]["command"]
            run = subprocess.run([BASH, "-c", cmd], cwd=self.dir, capture_output=True, timeout=60,
                                 env=dict(os.environ, PYTHONUNBUFFERED="1"))  # as the README tells you to set
            self.assertEqual(run.returncode, code, run.stderr)
            self.assertIn(b"THE REAL END", run.stdout[-3000:])
            self.assertLess(len(run.stdout), 9500)


if __name__ == "__main__":
    unittest.main()
