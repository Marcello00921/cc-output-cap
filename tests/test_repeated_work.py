import contextlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import repeated_work as rw  # noqa: E402

ONE = "SECRET-TEXT the first line of the file"
TWO = "SECRET-TEXT the second line of the file"


def call(ident, name="Bash", version="2.1.354", model="claude-opus-5-6", side=False, **asked):
    return {"type": "assistant", "version": version, "isSidechain": side, "message": {
        "id": "m" + ident, "model": model, "content": [{"type": "tool_use", "id": ident, "name": name, "input": asked}]}}


def result(ident, text, error=False):
    return {"type": "user", "message": {"content": [
        {"type": "tool_result", "tool_use_id": ident, "content": text, "is_error": error}]}}


class RepeatedWork(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def session(self, *rows, name="p/s.jsonl"):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("\n".join(r if isinstance(r, str) else json.dumps(r) for r in rows), encoding="utf-8")
        return path

    def one(self, *rows):
        return rw.scan_file(self.session(*rows))["2.1.354"]

    def test_a_repeat_inside_a_bundled_command_is_seen(self):
        res = self.one(call("a", command="cat x"), result("a", ONE),
                       call("b", command="ls; cat x; cat y"), result("b", f"{ONE}\n{TWO}"))
        self.assertEqual((res["tools"], res["same"]), (2, 0))
        self.assertEqual((res["new"], res["seen"]), (len(ONE) + len(TWO), len(ONE)))

    def test_line_numbers_and_file_names_do_not_hide_a_repeat(self):
        for prefix in ("     7\t", "7:", "7-", "7→", "src/app.py:7:", r"C:\src\app.py:7:"):
            with self.subTest(prefix):
                res = self.one(call("a"), result("a", ONE), call("b", command="other"), result("b", prefix + ONE))
                self.assertEqual((res["new"], res["seen"]), (len(ONE), len(ONE)))

    def test_times_dates_and_addresses_are_content(self):
        for first, second in (("10:00:01 ", "11:00:01 "), ("2025-12-27 ", "2026-12-27 "), ("10:00 ", "11:00 "),
                              ("app.log:7:10:00:01 ", "app.log:8:11:00:01 "), ("127.0.0.1:8080: ", "127.0.0.2:8081: ")):
            with self.subTest(first):
                res = self.one(call("a"), result("a", first + ONE), call("b", command="z"), result("b", second + ONE))
                self.assertEqual(res["seen"], 0)

    def test_a_line_twice_in_one_result_is_not_a_repeat(self):
        self.assertEqual(self.one(call("a"), result("a", f"{ONE}\n{ONE}"))["seen"], 0)

    def test_short_lines_are_left_out(self):
        res = self.one(call("a"), result("a", "}\nreturn x"), call("b", command="z"), result("b", "}\nreturn x"))
        self.assertEqual((res["new"], res["seen"]), (0, 0))

    def test_same_call_ignores_the_description(self):
        res = self.one(call("a", command="ls", description="list"), result("a", ""),
                       call("b", command="ls", description="list again"), result("b", "", error=True),
                       call("c", name="PowerShell", command="ls"), result("c", ""))
        self.assertEqual((res["same"], res["failed"]), (1, 1))

    def test_subagents_and_resumed_copies_do_not_count(self):
        rows = [call("a"), result("a", ONE), call("side", side=True)]
        self.session(*rows)
        self.session(*rows, call("b"), result("b", TWO), name="p/resumed.jsonl")
        self.session(call("sub"), name="p/s/subagents/agent-1.jsonl")
        sessions = rw.collect([self.root])["2.1.354"]
        self.assertEqual(sum(s["tools"] for s in sessions), 2)

    def test_broken_rows_are_skipped(self):
        res = self.one('{"tool_use": ', '"tool_use"', {"tool_": 1, "message": "x"}, result("ghost", ONE), call("a"))
        self.assertEqual((res["tools"], res["new"]), (1, 0))

    def test_table_and_json_print_numbers_only(self):
        self.session(call("a", command="SECRET-TEXT"), result("a", ONE), call("b", version="2.1.99"), result("b", [
            {"type": "text", "text": ONE}, {"type": "image"}]))
        for extra in ([], ["--json"], ["--by-model"]):
            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                self.assertEqual(rw.main([str(self.root), "--days", "0", *extra]), 0)
            self.assertNotIn("SECRET-TEXT", out.getvalue() + err.getvalue())
            self.assertLess(out.getvalue().index("2.1.99"), out.getvalue().index("2.1.354"))
            self.assertIn("100.0", out.getvalue())

    def test_exit_codes(self):
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(rw.main([str(self.root / "nowhere")]), 2)
            self.assertEqual(rw.main([str(self.root)]), 1)


if __name__ == "__main__":
    unittest.main()
