"""The plugin install path: manifests agree, and the hook command in hooks.json really trims."""
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import output_cap as oc  # noqa: E402
from tests.test_keep_tail import BASH  # noqa: E402


def load(*parts):
    return json.loads(ROOT.joinpath(*parts).read_text(encoding="utf-8"))


def hook():
    return load("hooks", "hooks.json")["hooks"]["PostToolUse"][0]


EVENT = json.dumps({
    "hook_event_name": "PostToolUse", "tool_name": "Bash", "tool_use_id": "toolu_01ABCDEFGH",
    "tool_input": {"command": "make"},
    "tool_response": {"stdout": "x" * 20000 + "LAST LINE", "stderr": "", "interrupted": False, "isImage": False},
})


class PluginTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.env = dict(os.environ, OUTPUT_CAP_DIR=os.path.join(self.tmp.name, "out"))

    def trimmed(self, run):
        self.assertEqual(run.returncode, 0, run.stderr)
        out = json.loads(run.stdout)["hookSpecificOutput"]["updatedToolOutput"]["stdout"]
        self.assertLess(len(out), 8000)
        self.assertTrue(out.endswith("LAST LINE"))

    def test_manifests_agree(self):
        plugin, entry = load(".claude-plugin", "plugin.json"), load(".claude-plugin", "marketplace.json")["plugins"][0]
        self.assertEqual(entry["name"], plugin["name"])
        self.assertEqual(entry["source"], "./")
        self.assertEqual(plugin["version"], oc.__version__)

    def test_matcher_covers_the_tools_the_hook_trims(self):
        for tool in ("Bash", "PowerShell", "mcp__server__query"):
            self.assertTrue(re.fullmatch(hook()["matcher"], tool), tool)
        self.assertIsNone(re.fullmatch(hook()["matcher"], "Read"))

    def test_both_halves_of_the_hook_command_run_the_same_script(self):
        halves = hook()["hooks"][0]["command"].split(" || ")
        self.assertEqual([h.split(" ", 1)[0] for h in halves], ["python", "python3"])
        for half in halves:
            script = half.split('"')[1].replace("${CLAUDE_PLUGIN_ROOT}", str(ROOT))
            self.trimmed(subprocess.run([sys.executable, script], input=EVENT, env=self.env,
                                        capture_output=True, text=True, timeout=60))

    @unittest.skipIf(os.name == "nt", "needs a PATH with a single interpreter name")
    def test_works_where_only_one_interpreter_name_exists(self):
        command = hook()["hooks"][0]["command"]
        for name in ("python", "python3"):
            folder = Path(self.tmp.name, "only-" + name)
            folder.mkdir()
            folder.joinpath(name).write_text(f'#!/bin/sh\nexec "{sys.executable}" "$@"\n', encoding="utf-8")
            folder.joinpath(name).chmod(0o755)
            env = dict(self.env, PATH=str(folder), CLAUDE_PLUGIN_ROOT=str(ROOT))
            with self.subTest(name):
                self.trimmed(subprocess.run([shutil.which("sh"), "-c", command], input=EVENT, env=env,
                                            capture_output=True, text=True, timeout=60))

    @unittest.skipUnless(BASH, "needs bash")
    def test_keep_tail_hook_is_silent_until_it_is_turned_on(self):
        entry = load("hooks", "hooks.json")["hooks"]["PreToolUse"][0]
        self.assertEqual(entry["matcher"], "Bash")
        event = json.dumps({"hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": {"command": "make"}})
        env = dict(self.env)
        for value, root, wanted in (("", "/no/such/folder", False), ("1", ROOT.as_posix(), True)):  # off: Python never starts
            env.update(OUTPUT_CAP_KEEP_TAIL=value, CLAUDE_PLUGIN_ROOT=root)
            run = subprocess.run([BASH, "-c", entry["hooks"][0]["command"]], input=event, env=env,
                                 capture_output=True, text=True, timeout=60)
            self.assertEqual((run.returncode, "updatedInput" in run.stdout), (0, wanted), run.stderr)

    def test_skill_runs_scripts_that_exist(self):
        text = ROOT.joinpath("skills", "growth", "SKILL.md").read_text(encoding="utf-8")
        names = set(re.findall(r"\$\{CLAUDE_PLUGIN_ROOT\}/([\w.]+)", text))
        self.assertEqual(names, {"context_growth.py", "output_cap.py"})
        for name in names:
            self.assertTrue(ROOT.joinpath(name).is_file(), name)


if __name__ == "__main__":
    unittest.main()
