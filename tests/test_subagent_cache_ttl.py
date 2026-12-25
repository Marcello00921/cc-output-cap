import contextlib
import io
import json
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import subagent_cache_ttl as sc  # noqa: E402

MARKER = "SECRET-TEXT"
START = datetime(2026, 12, 20, 10, tzinfo=timezone.utc)


def at(second):
    return (START + timedelta(seconds=second)).isoformat().replace("+00:00", "Z")


def user(second):
    return {"type": "user", "timestamp": at(second), "message": {"content": MARKER}}


def answer(second, ident, write, read, ttl="5m", model="claude-opus-5-5"):
    return {"type": "assistant", "timestamp": at(second), "message": {
        "id": ident, "model": model, "content": MARKER, "usage": {
            "input_tokens": 0, "cache_creation_input_tokens": write, "cache_read_input_tokens": read,
            "cache_creation": {f"ephemeral_{ttl}_input_tokens": write}}}}


class SubagentCacheTtl(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def agent(self, name, *rows, kind=None, folder="p/s1/subagents"):
        path = self.root / folder / f"agent-{name}.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("\n".join(r if isinstance(r, str) else json.dumps(r) for r in rows), encoding="utf-8")
        if kind:
            path.with_name(f"agent-{name}.meta.json").write_text(json.dumps({"agentType": kind}), encoding="utf-8")
        return path

    def run_one(self, *rows):
        return sc.simulate(sc.read_requests(self.agent("x", *rows)))

    def test_rewrite_after_a_pause_becomes_a_read_on_one_hour(self):
        res = self.run_one(user(0), answer(5, "a", 100_000, 0), user(605), answer(610, "b", 100_000, 0))
        self.assertEqual((res["paused"], res["rewrites"], res["rewritten"]), (1, 1, 100_000))
        self.assertAlmostEqual(res["5m"], 0.2 * 1.25 * 4)
        self.assertAlmostEqual(res["1h"], (0.1 * 2 + 0.1 * 0.05) * 4)

    def test_read_after_a_pause_becomes_a_rewrite_on_five_minutes(self):
        res = self.run_one(user(0), answer(5, "a", 80_000, 20_000, "1h"), user(605), answer(610, "b", 0, 100_000, "1h"))
        self.assertEqual((res["paused"], res["rewrites"], res["written_5m"]), (1, 0, 0))
        self.assertAlmostEqual(res["1h"], (0.08 * 2 + 0.12 * 0.05) * 4)
        # the 20,000 tokens found in cache on the first request stay a read
        self.assertAlmostEqual(res["5m"], (0.16 * 1.25 + 0.04 * 0.05) * 4)

    def test_pause_limits(self):
        for gap, paused in ((299, 0), (300, 1), (3599, 1), (3600, 0)):
            with self.subTest(gap=gap):
                res = self.run_one(user(0), answer(5, "a", 1000, 0), user(5 + gap), answer(9000, "b", 1000, 0))
                self.assertEqual(res["paused"], paused)

    def test_a_long_answer_is_not_a_pause(self):
        res = self.run_one(user(0), answer(5, "a", 1000, 0), user(10), answer(900, "b", 10, 1000))
        self.assertEqual(res["paused"], 0)

    def test_message_split_in_rows_counts_once_and_errors_do_not_count(self):
        path = self.agent("x", user(0), answer(5, "a", 1000, 0), answer(6, "a", 1000, 0), answer(7, "e", 0, 0),
                          "not json", "[]", '{"type": "assistant"}')
        self.assertEqual(len(sc.read_requests(path)), 1)

    def test_prices(self):
        self.assertEqual(sc.price("claude-opus-5-6", 1), (4, 0.05))
        self.assertEqual(sc.price("claude-haiku-4-5-20251001", 1), (1, 0.1))
        self.assertEqual(sc.price("claude-haiku-5-5", 100_000)[0], 0.10)
        self.assertEqual(sc.price("claude-haiku-5-5", 100_001)[0], 0.50)
        res = self.run_one(user(0), answer(5, "a", 1000, 0, model="someone-else"))
        self.assertEqual((res["unpriced"], res["5m"]), (1, 0))

    def test_types_workflows_and_repeated_transcripts(self):
        rows = (user(0), answer(5, "a", 1000, 0))
        self.agent("a", *rows, kind="builder")
        self.agent("a", *rows, kind="builder", folder="copy/s1/subagents")
        self.agent("b", *rows, kind="builder", folder="p/s1/subagents/workflows/w1")
        self.agent("c", *rows)
        stats = sc.collect([self.root])
        self.assertEqual({k: v["agents"] for k, v in stats.items()}, {"builder": 1, "workflow: builder": 1, "unknown": 1})

    def test_output_has_no_content(self):
        self.agent("a", user(0), answer(5, "a", 100_000, 0), user(605), answer(610, "b", 100_000, 0), kind="builder")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(sc.main([str(self.root), "--days", "0", "--least", "1"]), 0)
        self.assertNotIn(MARKER, out.getvalue())
        self.assertIn("builder", out.getvalue())
        self.assertIn("50%", out.getvalue())

    def test_exit_codes(self):
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(sc.main([str(self.root)]), 1)
            self.assertEqual(sc.main([str(self.root / "missing")]), 2)


if __name__ == "__main__":
    unittest.main()
