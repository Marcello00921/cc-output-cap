import inspect
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import context_growth as cg  # noqa: E402
import forwarded_messages  # noqa: E402
import subagent_cache_ttl  # noqa: E402


def assistant(mid, version, ctx, tool=None, side=False):
    content = [{"type": "text", "text": "ok"}]
    if tool:
        content.append({"type": "tool_use", "id": tool[0], "name": tool[1], "input": {}})
    return {
        "type": "assistant",
        "version": version,
        "isSidechain": side,
        "message": {
            "id": mid,
            "content": content,
            "usage": {
                "input_tokens": 2,
                "cache_read_input_tokens": ctx - 2 - 100,
                "cache_creation_input_tokens": 100,
                "output_tokens": 50,
            },
        },
    }


def result(tool_id, version, text, as_list=False, side=False):
    content = [{"type": "text", "text": text}] if as_list else text
    return {
        "type": "user",
        "version": version,
        "isSidechain": side,
        "message": {"content": [{"type": "tool_result", "tool_use_id": tool_id, "content": content}]},
    }


def write(path, rows):
    with open(path, "w", encoding="utf-8") as f:
        for r in rows:
            f.write(json.dumps(r) + "\n")
        f.write("not json\n")


class ContextGrowthTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        # Session A on 2.1.349: 10,000 -> 11,000 -> 12,500; one Bash result of 900 chars.
        write(
            self.dir / "a.jsonl",
            [
                assistant("m1", "2.1.349", 10_000, tool=("t1", "Bash")),
                # The same message id repeated (thinking + tool_use rows) is counted once.
                assistant("m1", "2.1.349", 10_000),
                result("t1", "2.1.349", "x" * 900),
                assistant("m2", "2.1.349", 11_000, tool=("t2", "Read")),
                result("t2", "2.1.349", "y" * 50_000),  # not a shell tool: ignored
                assistant("m3", "2.1.349", 12_500),
                # A sub-agent call is left out by default.
                assistant("s1", "2.1.349", 90_000, tool=("t9", "Bash"), side=True),
                result("t9", "2.1.349", "z" * 30_000, side=True),
            ],
        )
        # Session B on 2.1.351: 20,000 -> 25,000 -> 8,000 (compaction) -> 14,000.
        (self.dir / "sub").mkdir()
        write(
            self.dir / "sub" / "b.jsonl",
            [
                assistant("n1", "2.1.351", 20_000, tool=("u1", "Bash")),
                result("u1", "2.1.351", "a" * 12_000, as_list=True),
                assistant("n2", "2.1.351", 25_000, tool=("u2", "PowerShell")),
                result("u2", "2.1.351", "b" * 3_000),
                assistant("n3", "2.1.351", 8_000),
                assistant("n4", "2.1.351", 14_000),
            ],
        )

    def tearDown(self):
        self.tmp.cleanup()

    def rows(self, **kw):
        stats = cg.collect([self.dir], 0, kw.get("side", False))
        return {r["version"]: r for r in cg.summarize(stats, 10_000)}

    def test_growth_counts_each_message_once(self):
        r = self.rows()["2.1.349"]
        self.assertEqual(r["calls"], 3)
        self.assertEqual(r["growth_per_call"], round((1_000 + 1_500) / 3))
        self.assertEqual(r["max_ctx"], 12_500)

    def test_compaction_drop_is_not_negative_growth(self):
        r = self.rows()["2.1.351"]
        self.assertEqual(r["calls"], 4)
        self.assertEqual(r["growth_per_call"], round((5_000 + 6_000) / 4))

    def test_shell_results_only_bash_and_powershell(self):
        a = self.rows()["2.1.349"]
        self.assertEqual(a["shell_results"], 1)
        self.assertEqual(a["shell_median"], 900)
        b = self.rows()["2.1.351"]
        self.assertEqual(b["shell_results"], 2)
        self.assertEqual(b["shell_big_pct"], 50.0)  # list content counted as text

    def test_sidechains_only_when_asked(self):
        self.assertEqual(self.rows()["2.1.349"]["calls"], 3)
        with_side = self.rows(side=True)["2.1.349"]
        self.assertEqual(with_side["calls"], 4)
        self.assertEqual(with_side["shell_results"], 2)

    def test_tool_calls_per_response_and_command_length(self):
        def call(mid, tool_id, command, model="model-a"):
            row = assistant(mid, "2.1.352", 1_000, tool=(tool_id, "Bash"))
            row["message"]["content"][1]["input"] = {"command": command}
            row["message"]["model"] = model
            return row

        synthetic = assistant("syn", "2.1.352", 500)
        synthetic["message"]["model"] = "<synthetic>"
        d = self.dir / "behaviour"
        d.mkdir()
        write(
            d / "c.jsonl",
            [
                # One response, two tool calls, written as two transcript rows.
                call("m1", "t1", "ls"),
                call("m1", "t2", "git log"),
                result("t1", "2.1.352", "x" * 100),
                result("t2", "2.1.352", "x" * 300),
                call("m2", "t3", "cat a.py", model="model-b"),
                result("t3", "2.1.352", "y" * 9_000),
                synthetic,
            ],
        )
        (row,) = cg.summarize(cg.collect([d], 0, False), 10_000)
        self.assertEqual((row["calls"], row["tools_per_response"], row["command_median"]), (2, 1.5, 7))
        self.assertNotIn("model", row)
        a, b = cg.summarize(cg.collect([d], 0, False, True), 10_000)
        self.assertEqual((a["model"], a["tools_per_response"], a["shell_median"]), ("model-a", 2.0, 200))
        self.assertEqual((b["model"], b["tools_per_response"], b["shell_median"]), ("model-b", 1.0, 9_000))
        buf = io.StringIO()
        with redirect_stdout(buf):
            self.assertEqual(cg.main([str(d), "--days", "0", "--by-model"]), 0)
        self.assertIn("model-b", buf.getvalue())
        self.assertNotIn("git log", buf.getvalue())  # command text never printed

    def test_batched_tool_calls_raise_growth_per_call_not_per_tool(self):
        # The same four tool calls, 1,000 tokens each: one per response, then all in one response.
        def tools(mid, version, ctx, ids):
            row = assistant(mid, version, ctx)
            row["message"]["content"] = [{"type": "tool_use", "id": i, "name": "Read", "input": {}} for i in ids]
            return row

        d = self.dir / "batch"
        d.mkdir()
        one = [tools(f"a{i}", "2.1.348", 10_000 + 1_000 * i, [f"t{i}"]) for i in range(4)]
        write(d / "one.jsonl", one + [assistant("a4", "2.1.348", 14_000)])
        batch = tools("b0", "2.1.353", 10_000, ["u0", "u1", "u2", "u3"])
        write(d / "all.jsonl", [batch, assistant("b1", "2.1.353", 14_000)])
        one, batch = cg.summarize(cg.collect([d], 0, False), 10_000)
        self.assertEqual((one["growth_per_call"], batch["growth_per_call"]), (800, 2_000))
        self.assertEqual((one["growth_per_tool"], batch["growth_per_tool"]), (1_000, 1_000))
        self.assertEqual((one["read_per_tool"], batch["read_per_tool"]), (15_000, 6_000))
        no_tools = cg.summarize({"2.1.353": {**cg.new_bucket(), "calls": 1, "ctx": [5]}}, 10_000)[0]
        self.assertEqual((no_tools["growth_per_tool"], no_tools["read_per_tool"]), (0, 0))

    def test_zero_context_rows_do_not_inflate_growth(self):
        # Claude Code writes rows with all-zero usage (<synthetic>: API error, interrupt).
        zero = assistant("e1", "2.1.352", 500)
        zero["message"]["usage"] = dict.fromkeys(zero["message"]["usage"], 0)
        synthetic = dict(zero, message=dict(zero["message"], id="e2", model="<synthetic>"))
        d = self.dir / "zero"
        d.mkdir()
        write(
            d / "d.jsonl",
            [assistant("m1", "2.1.352", 100_000), synthetic, zero, assistant("m2", "2.1.352", 101_000)],
        )
        (row,) = cg.summarize(cg.collect([d], 0, False), 10_000)
        self.assertEqual((row["calls"], row["growth_per_call"]), (2, 500))

    def test_by_atis_splits_rows_by_latch_value(self):
        def latch(value):
            return {"type": "atis-latch", "atis": value, "sessionId": "s"}

        d = self.dir / "atis"
        d.mkdir()
        write(
            d / "e.jsonl",
            [
                assistant("m0", "2.1.352", 1_000),
                latch(""),
                assistant("m1", "2.1.352", 2_000),
                latch("abcdef0123456789"),
                assistant("m2", "2.1.352", 9_000, tool=("t1", "Bash")),
                result("t1", "2.1.352", "x" * 700),
            ],
        )
        rows = cg.summarize(cg.collect([d], 0, False, False, True), 10_000)
        got = [(r["atis"], r["calls"], r["growth_per_call"], r["shell_results"]) for r in rows]
        self.assertEqual(got, [("abcdef", 1, 7_000, 1), ("empty", 1, 1_000, 0), ("none", 1, 0, 0)])
        (plain,) = cg.summarize(cg.collect([d], 0, False), 10_000)
        self.assertNotIn("atis", plain)
        self.assertEqual(plain["calls"], 3)
        buf = io.StringIO()
        with redirect_stdout(buf):
            self.assertEqual(cg.main([str(d), "--days", "0", "--by-atis", "--by-model"]), 0)
        self.assertIn("abcdef", buf.getvalue())
        self.assertNotIn("abcdef0", buf.getvalue())

    def test_versions_sorted_numerically(self):
        stats = {v: {"calls": 1, "growth": 0, "ctx": [1], "shell": []} for v in ("2.1.99", "2.1.351", "2.1.100")}
        self.assertEqual([r["version"] for r in cg.summarize(stats, 10)], ["2.1.99", "2.1.100", "2.1.351"])

    def test_cli_json_and_table(self):
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = cg.main([str(self.dir), "--days", "0", "--json"])
        self.assertEqual(rc, 0)
        self.assertEqual([r["version"] for r in json.loads(buf.getvalue())], ["2.1.349", "2.1.351"])
        proc = subprocess.run(
            [sys.executable, str(ROOT / "context_growth.py"), str(self.dir), "--days", "0"],
            capture_output=True,
            text=True,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("growth/call", proc.stdout)
        self.assertNotIn("xxxx", proc.stdout)  # never prints message content

    def test_cli_missing_and_empty(self):
        self.assertEqual(cg.main([str(self.dir / "nope")]), 2)
        empty = self.dir / "empty"
        empty.mkdir()
        self.assertEqual(cg.main([str(empty), "--days", "0"]), 1)

    def test_subagent_folders_are_opened_only_on_request(self):
        folder = self.dir / "session" / "subagents"
        folder.mkdir(parents=True)
        write(folder / "agent-1.jsonl", [assistant("z1", "2.1.360", 5_000, side=True)])
        root = cg.transcripts(self.dir, False)
        self.assertEqual([p.name for p in root], ["a.jsonl", "b.jsonl"])
        self.assertNotIn("2.1.360", self.rows())
        self.assertEqual(self.rows(side=True)["2.1.360"]["calls"], 1)
        # A subagents folder given by name is read.
        self.assertEqual([p.name for p in cg.transcripts(folder, False)], ["agent-1.jsonl"])

    def test_says_how_much_there_is_to_read_and_keeps_json_clean(self):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            self.assertEqual(cg.main([str(self.dir), "--days", "0", "--json"]), 0)
        self.assertEqual(len(json.loads(out.getvalue())), 2)
        self.assertEqual(err.getvalue(), "reading 2 transcripts, under 1 MB\n")

    def test_progress_in_a_terminal_reaches_the_end_and_clears_the_line(self):
        class Terminal(io.StringIO):
            def isatty(self):
                return True

        err = Terminal()
        with redirect_stderr(err):
            self.assertEqual(list(cg.with_progress([("a", 1), ("b", 3)])), ["a", "b"])
        self.assertTrue(err.getvalue().startswith("reading 2 transcripts"))
        self.assertTrue(err.getvalue().endswith(" \r"))
        with redirect_stderr(err):
            self.assertEqual(list(cg.with_progress([])), [])

    def test_single_file_scripts_share_the_same_progress_code(self):
        code = [inspect.getsource(m.with_progress) for m in (cg, forwarded_messages, subagent_cache_ttl)]
        self.assertEqual(len(set(code)), 1)

    def test_narrow_terminal_drops_columns_and_says_which(self):
        rows = cg.summarize(cg.collect([self.dir], 0, False), 10_000)
        full = cg.render(rows, 10_000)
        self.assertNotIn("hidden", full)
        for width in (80, 100, 120):
            text = cg.render(rows, 10_000, width).splitlines()
            self.assertLessEqual(max(map(len, text[:-1])), width)
            self.assertIn("--wide", text[-1])
            for name in ("growth/call", "growth/tool", "median", ">10,000"):
                self.assertIn(name, text[0])
        self.assertEqual(cg.render(rows, 10_000, 500), full)

    def test_share_of_large_results(self):
        rows = cg.summarize(cg.collect([self.dir], 0, False), 10_000)
        # 900, 12,000 and 3,000 characters: one of three results holds 12,000 of 15,900.
        self.assertIn("33.3% of the results, 75% of the characters", cg.big_share(rows, 10_000))
        self.assertIn("No Bash or PowerShell result", cg.big_share(
            cg.summarize(cg.collect([self.dir], 0, False), 50_000), 50_000))

    def test_missing_default_folder_says_what_to_do(self):
        import repeated_work
        with tempfile.TemporaryDirectory() as home, mock.patch.dict(os.environ, CLAUDE_CONFIG_DIR=home):
            for module in (cg, repeated_work):
                for args, hinted in (([], True), ([str(Path(home, "mine"))], False)):
                    with self.subTest(module=module.__name__, args=args), redirect_stderr(io.StringIO()) as err:
                        self.assertEqual(module.main(args), 2)
                        self.assertIn("not found: ", err.getvalue())
                        self.assertEqual("CLAUDE_CONFIG_DIR" in err.getvalue(), hinted)


if __name__ == "__main__":
    unittest.main()
