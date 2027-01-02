# -*- coding: utf-8 -*-
"""Tests for output_cap. Run: python -m unittest"""
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import output_cap as oc  # noqa: E402

BASE = {"stdout": "", "stderr": "", "interrupted": False, "isImage": False, "extra": {"k": 1}}
LONG = "START" + "x" * 50000 + "END-OF-LOG"


def ev(tool, resp, cmd="x"):
    return {"hook_event_name": "PostToolUse", "tool_name": tool, "tool_use_id": "toolu_01ABCDEFGH",
            "tool_input": {"command": cmd}, "tool_response": resp}


class OutputCapTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="output_cap_test_")
        self._old = os.environ.get("OUTPUT_CAP_DIR")
        os.environ["OUTPUT_CAP_DIR"] = self.dir

    def tearDown(self):
        if self._old is None:
            os.environ.pop("OUTPUT_CAP_DIR", None)
        else:
            os.environ["OUTPUT_CAP_DIR"] = self._old
        shutil.rmtree(self.dir, ignore_errors=True)

    def test_short_untouched(self):
        self.assertIsNone(oc.decide(ev("Bash", dict(BASE, stdout="a" * 500))))

    def test_long_bash_head_tail_shape_and_raw(self):
        s = oc.decide(ev("Bash", dict(BASE, stdout=LONG, stderr="short warning")))
        self.assertIsNotNone(s)
        self.assertEqual(s["hookSpecificOutput"]["hookEventName"], "PostToolUse")
        n = s["hookSpecificOutput"]["updatedToolOutput"]
        self.assertTrue(n["stdout"].startswith("START") and n["stdout"].endswith("END-OF-LOG"))
        self.assertIn("output_cap", n["stdout"])
        self.assertLess(len(n["stdout"]), 8000)
        self.assertEqual(set(n), set(BASE), "the tool output shape changed")
        self.assertEqual((n["extra"], n["interrupted"]), ({"k": 1}, False))
        self.assertEqual(n["stderr"], "short warning", "short stderr was trimmed")
        path = re.search(r"full output in (.+?) - read", n["stdout"]).group(1)
        self.assertIn(LONG, pathlib.Path(path).read_text(encoding="utf-8"))
        self.assertLess(len(json.dumps(s)), 9000)

    def test_retention_removes_only_old_raw_files(self):
        d, past = pathlib.Path(self.dir), time.time() - (oc.KEEP_DAYS + 1) * 86400
        for name in ("old.txt", "OLD2.TXT", "recent.txt", "_log.jsonl"):
            (d / name).write_text("x")
            if name != "recent.txt":
                os.utime(d / name, (past, past))
        # one listing of the folder, not one stat per path: 16,000 files took 1.4 s on Windows
        with mock.patch.object(pathlib.Path, "glob", side_effect=AssertionError("glob in the hot path")):
            oc._new_file({"tool_use_id": "toolu_01ABCDEFGH", "tool_name": "Bash"})
        self.assertEqual(sorted(x.name for x in d.iterdir()), ["_log.jsonl", "recent.txt"])

    def test_two_short_streams_over_cap_untouched(self):
        self.assertIsNone(oc.decide(ev("Bash", dict(BASE, stdout="a" * 6000, stderr="e" * 6500))))

    def test_shell_just_over_head_plus_tail_untouched(self):
        self.assertIsNone(oc.decide(ev("Bash", dict(BASE, stdout="a" * 7050, stderr="e" * 6000))))
        self.assertEqual(list(pathlib.Path(self.dir).iterdir()), [])
        # stderr just over the limit while stdout is long: only stdout is trimmed
        s = oc.decide(ev("Bash", dict(BASE, stdout="a" * 20000, stderr="e" * 7050)))
        n = s["hookSpecificOutput"]["updatedToolOutput"]
        self.assertLess(len(n["stdout"]), 8000)
        self.assertEqual(n["stderr"], "e" * 7050)

    def test_mcp_just_over_limit_untouched(self):
        os.environ["OUTPUT_CAP_CHARS"] = "5000"
        try:
            self.assertIsNone(oc.decide(ev("mcp__srv__q", "m" * 6000)))
            self.assertIsNone(oc.decide(ev("mcp__srv__q", "m" * 7050)))
            self.assertEqual(list(pathlib.Path(self.dir).iterdir()), [])
        finally:
            os.environ.pop("OUTPUT_CAP_CHARS", None)

    def test_long_stderr_trimmed(self):
        s = oc.decide(ev("Bash", dict(BASE, stdout="ok", stderr="E" + "e" * 30000 + "Z")))
        n = s["hookSpecificOutput"]["updatedToolOutput"]
        self.assertTrue(n["stderr"].startswith("E") and n["stderr"].endswith("Z") and len(n["stderr"]) < 8000)
        self.assertEqual(n["stdout"], "ok")

    def test_image_untouched(self):
        self.assertIsNone(oc.decide(ev("Bash", dict(BASE, stdout="a" * 50000, isImage=True))))

    def test_exempt_commands(self):
        self.assertIsNone(oc.decide(ev("Bash", dict(BASE, stdout="a" * 50000), cmd="python x.py  # no-cap")))
        self.assertIsNone(oc.decide(ev("Bash", dict(BASE, stdout="a" * 50000), cmd="sed -n 1,999p %s/x.txt" % self.dir)))

    def test_cap_from_env(self):
        os.environ["OUTPUT_CAP_CHARS"] = "60000"
        try:
            self.assertIsNone(oc.decide(ev("Bash", dict(BASE, stdout=LONG))))
        finally:
            os.environ.pop("OUTPUT_CAP_CHARS", None)

    def test_mcp_shapes(self):
        s = oc.decide(ev("mcp__srv__q", [{"type": "text", "text": "A" + "m" * 40000 + "Z"}]))
        self.assertIsInstance(s["hookSpecificOutput"]["updatedToolOutput"], list)
        self.assertIsNone(oc.decide(ev("mcp__srv__q", [{"type": "text", "text": "m" * 40000},
                                                       {"type": "image", "data": "..."}])))
        s = oc.decide(ev("mcp__srv__q", "m" * 40000))
        self.assertIsInstance(s["hookSpecificOutput"]["updatedToolOutput"], str)
        s = oc.decide(ev("mcp__srv__q", {"content": [{"type": "text", "text": "m" * 40000}], "isError": False}))
        self.assertIs(s["hookSpecificOutput"]["updatedToolOutput"]["isError"], False)

    def test_other_tools_and_events_untouched(self):
        self.assertIsNone(oc.decide(ev("Read", {"file": "m" * 40000})))
        self.assertIsNone(oc.decide(dict(ev("Bash", dict(BASE, stdout=LONG)), hook_event_name="PreToolUse")))

    def run_with_open_stdin(self, *args):
        # Keep the writer open so a hook read would wait for EOF.
        reader, writer = os.pipe()
        with os.fdopen(reader, "rb") as stdin, os.fdopen(writer, "wb"):
            return subprocess.run([sys.executable, str(ROOT / "output_cap.py"), *args],
                                  stdin=stdin, capture_output=True, text=True, timeout=10)

    def test_help_without_reading_stdin(self):
        for flag in ("--help", "-h"):
            with self.subTest(flag):
                p = self.run_with_open_stdin(flag)
                self.assertEqual((p.returncode, p.stderr), (0, ""))
                self.assertIn("usage", p.stdout.lower())
                for name in ("--report", "--tail-rules", "--keep-tail", "OUTPUT_CAP_CHARS",
                             "OUTPUT_CAP_DIR", "OUTPUT_CAP_KEEP_TAIL"):
                    self.assertIn(name, p.stdout)

    def test_unknown_argument_without_reading_stdin(self):
        p = self.run_with_open_stdin("--reports")
        self.assertEqual((p.returncode, p.stdout), (2, ""))
        self.assertEqual(len(p.stderr.splitlines()), 1)
        flags = re.findall(r"-{1,2}[a-z-]+", p.stderr)
        for name in ("--reports", "-h", "--help", "--report", "--tail-rules", "--keep-tail"):
            self.assertIn(name, flags)

    def test_end_to_end_process(self):
        """The real hook path: JSON on stdin -> JSON on stdout, rc 0; garbage in -> nothing out, rc 0."""
        script = str(ROOT / "output_cap.py")
        p = subprocess.run([sys.executable, script], input=json.dumps(ev("Bash", dict(BASE, stdout=LONG))).encode("utf-8"),
                           capture_output=True, env=dict(os.environ), timeout=60)
        self.assertEqual(p.returncode, 0)
        self.assertIn("updatedToolOutput", json.loads(p.stdout.decode("utf-8"))["hookSpecificOutput"])
        p = subprocess.run([sys.executable, script], input=b"{not json", capture_output=True,
                           env=dict(os.environ), timeout=60)
        self.assertEqual((p.returncode, p.stdout), (0, b""))

    def test_trim_log(self):
        oc.decide(ev("Bash", dict(BASE, stdout=LONG)))
        oc.decide(ev("mcp__srv__q", "m" * 40000))
        lines = (pathlib.Path(self.dir) / "_log.jsonl").read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(lines), 2)
        self.assertGreater(json.loads(lines[0])["before"], json.loads(lines[0])["after"])

    def test_report_adds_up_the_log(self):
        self.assertIn("nothing trimmed yet", oc.report())
        oc.decide(ev("Bash", dict(BASE, stdout=LONG)))
        oc.decide(ev("mcp__srv__q", "m" * 40000))
        with open(pathlib.Path(self.dir) / "_log.jsonl", "a", encoding="utf-8") as f:
            f.write("not json\n")
        rows = [json.loads(x) for x in (pathlib.Path(self.dir) / "_log.jsonl").read_text(encoding="utf-8").splitlines()[:2]]
        text = oc.report()
        self.assertTrue(text.startswith("2 large outputs trimmed"), text)
        self.assertIn(f"{sum(r['before'] for r in rows):,} characters became {sum(r['after'] for r in rows):,}", text)
        run = subprocess.run([sys.executable, str(ROOT / "output_cap.py"), "--report"], capture_output=True,
                             text=True, stdin=subprocess.DEVNULL, timeout=60)
        self.assertEqual((run.returncode, run.stdout.strip()), (0, text))


if __name__ == "__main__":
    unittest.main()
