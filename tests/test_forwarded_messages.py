import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path

import forwarded_messages as fm

MARKER = "ZEBRA-4410 private text"


def typed(stamp, mode):
    return {"type": "user", "timestamp": stamp, "permissionMode": mode, "message": {"content": "hi"}}


def copy(text, **extra):
    att = {"type": "queued_command", "prompt": text, "forwardedIntent": {"source": "typed"}}
    att.update(extra)
    return {"type": "attachment", "timestamp": "2026-12-20T10:00:01Z", "attachment": att}


class ForwardedMessages(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def write(self, name, *rows):
        path = self.root / "proj" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("\n".join(r if isinstance(r, str) else json.dumps(r) for r in rows), encoding="utf-8")

    def agent(self, name, start, *rows, session="s1", version="2.1.352"):
        first = {"type": "user", "timestamp": start, "version": version, "message": {"content": "task"}}
        self.write(f"{session}/subagents/agent-{name}.jsonl", first, *rows)

    def test_mode_is_the_last_one_before_the_start(self):
        self.write("s1.jsonl", typed("2026-12-20T09:00:00Z", "auto"), typed("2026-12-20T11:00:00Z", "manual"))
        self.agent("a", "2026-12-20T10:00:00Z", copy("x"))
        self.agent("b", "2026-12-20T12:00:00Z")
        stats = fm.collect([self.root])
        self.assertEqual(len(stats[("2.1.352", "auto", "agent")][0]), 1)
        self.assertEqual(stats[("2.1.352", "manual", "agent")], [[]])

    def test_agent_started_before_any_message_is_left_out(self):
        self.write("s1.jsonl", typed("2026-12-20T09:00:00Z", "auto"))
        self.agent("a", "2026-12-20T08:00:00Z")
        self.assertEqual(fm.collect([self.root]), {})

    def test_start_ignores_the_time_of_a_copied_message(self):
        self.write("s1.jsonl", typed("2026-12-20T09:00:00Z", "manual"), typed("2026-12-20T09:30:00Z", "auto"))
        old = copy("x")
        old["timestamp"] = "2026-12-20T08:59:59Z"  # stamped before the first stored mode
        self.write("s1/subagents/agent-a.jsonl", old,
                   {"type": "user", "timestamp": "2026-12-20T10:00:00Z", "version": "2.1.352"})
        self.assertEqual(list(fm.collect([self.root])), [("2.1.352", "auto", "agent")])

    def test_only_forwarded_messages_count(self):
        self.write("s1.jsonl", typed("2026-12-20T09:00:00Z", "auto"))
        plain = copy("from the coordinator")
        del plain["attachment"]["forwardedIntent"]
        saved_request = {"type": "attachment", "attachment": {"type": "prompt_snapshot", "text": MARKER}}
        self.agent("a", "2026-12-20T10:00:00Z", plain, saved_request, "not json", "[]")
        self.assertEqual(fm.collect([self.root]), {("2.1.352", "auto", "agent"): [[]]})

    def test_repeated_message_and_block_prompt(self):
        self.write("s1.jsonl", typed("2026-12-20T09:00:00Z", "auto"))
        blocks = [{"type": "text", "text": "same"}]
        self.agent("a", "2026-12-20T10:00:00Z", copy("same"), copy(blocks))
        self.agent("b", "2026-12-20T10:00:00Z", copy("same"), copy("other"))
        cells = fm.table(fm.collect([self.root])).splitlines()[1].split()
        self.assertEqual(cells, ["2.1.352", "auto", "agent", "2", "2", "1", "2", "8", "9"])

    def test_workflow_subagent_has_its_own_row_and_the_session_mode(self):
        self.write("s1.jsonl", typed("2026-12-20T09:00:00Z", "auto"))
        self.write("s1/subagents/workflows/w1/agent-n.jsonl",
                   {"type": "user", "timestamp": "2026-12-20T10:00:00Z", "version": "2.1.352"}, copy("x"))
        self.assertIn(("2.1.352", "auto", "workflow"), fm.collect([self.root]))

    def test_no_stored_mode_is_unknown(self):
        self.write("s1.jsonl", {"type": "user", "timestamp": "2026-12-20T09:00:00Z"})
        self.agent("a", "2026-12-20T10:00:00Z", copy("x"))
        self.assertIn(("2.1.352", "unknown", "agent"), fm.collect([self.root]))

    def test_never_prints_content(self):
        self.write("s1.jsonl", typed("2026-12-20T09:00:00Z", "auto"))
        self.agent("a", "2026-12-20T10:00:00Z", copy(MARKER))
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(fm.main([str(self.root), "--days", "0"]), 0)
        self.assertIn("2.1.352", out.getvalue())
        self.assertNotIn("ZEBRA", out.getvalue())

    def test_empty_and_missing_folder(self):
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(fm.main([str(self.root)]), 1)
            self.assertEqual(fm.main([str(self.root / "nope")]), 2)


if __name__ == "__main__":
    unittest.main()
