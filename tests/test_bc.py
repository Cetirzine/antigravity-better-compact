"""Unit + end-to-end tests for better-compact. Run: python3 -m unittest discover -s tests -v"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))


def _row(step, typ, **kw):
    d = {"step_index": step, "source": "MODEL", "type": typ, "status": "DONE"}
    d.update(kw)
    return json.dumps(d, ensure_ascii=False) + "\n"


def _planner(step, ctx, calls=(), model="gemini-test"):
    return _row(step, "PLANNER_RESPONSE", model=model, input_tokens=1000, cache_read_tokens=ctx - 1000,
                tool_calls=[{"name": n, "args": {k: json.dumps(v) for k, v in a.items()}} for n, a in calls])


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="bc-test-"))
        os.environ["PLUGIN_DATA"] = str(self.tmp / "data")
        os.environ["ANTIGRAVITY_APP_DATA_DIR"] = str(self.tmp / "agy")
        import importlib

        import bc_core
        importlib.reload(bc_core)
        self.core = bc_core
        self.cfg = bc_core.load_config()
        self.cfg["thresholdTokens"] = 100000
        self.conv = "conv-1"
        self.logs = self.tmp / "agy" / "brain" / self.conv / ".system_generated" / "logs"
        self.logs.mkdir(parents=True)
        self.tp = self.logs / "transcript.jsonl"
        self.src = self.tmp / "proj" / "api.py"
        self.src.parent.mkdir(parents=True)
        self.src.write_text("def handler(req: Request) -> Response:\n    return ok(req)\n", encoding="utf-8")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def write(self, *lines, mode="a"):
        with self.tp.open(mode, encoding="utf-8") as fh:
            fh.writelines(lines)

    def payload(self):
        return {"conversationId": self.conv, "transcriptPath": str(self.tp),
                "artifactDirectoryPath": str(self.tp.parent.parent.parent), "hookEventName": "PreInvocation"}


class TestExtraction(Base):
    def test_pins(self):
        text = ("请重构登录模块。\n不要修改 src/geometry/ 目录。\n能不能顺便看看性能？\n"
                "```\nnever touch this code line\n```\nPIN: 接口 handler(req) 签名不能变\n"
                "You must keep the public API stable.")
        pins = self.core.extract_pins(text, 3, self.cfg)
        texts = [p["text"] for p in pins]
        self.assertIn("不要修改 src/geometry/ 目录。", texts)
        self.assertIn("接口 handler(req) 签名不能变", texts)
        self.assertTrue(any("must keep the public API" in t for t in texts))
        self.assertFalse(any("能不能" in t for t in texts), "question form must not become a pin")
        self.assertFalse(any("never touch this code" in t for t in texts), "code blocks are skipped")
        self.assertEqual([p["kind"] for p in pins if "handler" in p["text"]], ["explicit"])

    def test_system_blocks_are_not_pins(self):
        raw = ("<USER_REQUEST>\n不要修改 api.py。\n</USER_REQUEST>\n<ADDITIONAL_METADATA>\nYou must keep time.\n"
               "</ADDITIONAL_METADATA>\n<USER_SETTINGS_CHANGE>\nNo need to comment. Always use a readable name.\n"
               "</USER_SETTINGS_CHANGE>")
        clean = self.core._clean_user_text(raw)
        self.assertEqual(clean, "不要修改 api.py。")

    def test_threshold_lookup_order(self):
        cal = {"threshold": 505000,
               "byModel": {"?": {"n": 54, "nRecent": 10, "median": 253000},
                           "gemini-4-hydrogen-high": {"n": 7, "nRecent": 7, "median": 511000},
                           "gemini-3.8-flash-low": {"n": 3, "nRecent": 3, "median": 256000}},
               "byFamily": {"gemini-4-hydrogen": {"n": 26, "nRecent": 10, "median": 510000}}}
        self.core.atomic_write(self.core.calibration_path(), json.dumps(cal))
        cfg = dict(self.cfg, thresholdTokens="auto", modelThresholds={})
        t = self.core.threshold_for
        self.assertEqual(t(cfg, "gemini-4-hydrogen-high"), 511000, "exact model")
        self.assertEqual(t(cfg, "gemini-4-hydrogen-low"), 510000, "family fallback for unseen effort level")
        self.assertEqual(t(cfg, "gemini-3.8-flash-low"), 256000)
        self.assertEqual(t(cfg, "gemini-3.6-flash-high"), 256000, "prior for unseen flash")
        self.assertEqual(t(cfg, "gemini-4-argon-high"), 512000, "prior for unseen gemini 4")
        self.assertEqual(t(cfg, "?"), 505000, "stale '?' bucket never used")
        self.assertEqual(t(cfg, ""), 505000)
        cfg["modelThresholds"] = {"gemini-4-hydrogen-*": 300000}
        self.assertEqual(t(cfg, "gemini-4-hydrogen-low"), 300000, "user override wins")
        self.assertEqual(self.core.model_family("gemini-4-neon-xhigh"), "gemini-4-neon")
        self.assertEqual(self.core.model_family("gemini-3.5-flash-extra-low"), "gemini-3.5-flash")

    def test_unquote_arg(self):
        self.assertEqual(self.core.unquote_arg('"/a/b.py"'), "/a/b.py")
        self.assertEqual(self.core.unquote_arg("plain"), "plain")

    def test_file_window_centres_on_edit(self):
        lines = [f"line {i} " + "x" * 60 for i in range(2000)]
        lines[1500] = "def target_function(): pass"
        win, label = self.core._file_window("\n".join(lines), "def target_function(): pass", 1500)
        self.assertIn("target_function", win)
        self.assertLessEqual(self.core.est_tokens(win), 1500)
        self.assertIn("围绕最近一次修改", label)


class TestPipeline(Base):
    def test_incremental_scan_and_watermarks(self):
        self.write(_row(0, "USER_INPUT", content="<USER_REQUEST>修复测试。不要修改 tests/ 目录。</USER_REQUEST>"),
                   _planner(1, 20000, [("read_file", {"Path": str(self.src)})]),
                   _row(2, "GENERIC", content="file content"))
        out = self.core.handle_pre_invocation(self.payload(), self.cfg)
        self.assertEqual(out, {}, "20% usage: nothing to inject")
        st = self.core.load_state(self.conv)
        self.assertEqual(st["files"][str(self.src)]["reads"], 1)
        off1 = st["offset"]

        self.write(_planner(3, 75000, [("edit_file", {"Path": str(self.src), "Replacement": "return ok(req)"})]),
                   _row(4, "GENERIC", content="Made 1 replacement"))
        out = self.core.handle_pre_invocation(self.payload(), self.cfg)
        msg = out["injectSteps"][0]["systemMessage"]
        self.assertIn("better_compact_handoff.md", msg["systemMessage"])
        self.assertIn("user_markdown", msg["metadata"])
        st = self.core.load_state(self.conv)
        self.assertGreater(st["offset"], off1)
        self.assertEqual(st["files"][str(self.src)]["edits"], 1)

        self.assertEqual(self.core.handle_pre_invocation(self.payload(), self.cfg), {}, "warn is idempotent")
        self.write(_planner(5, 91000))
        out = self.core.handle_pre_invocation(self.payload(), self.cfg)
        self.assertIn("压缩摘要", out["injectSteps"][0]["systemMessage"]["systemMessage"])

    def test_error_capture_and_resolution(self):
        fail = ("Command exited with code 1.\n\nCommand output:\nrunning\nTraceback (most recent call last):\n"
                "  File \"t.py\", line 3\nKeyError: 'l0_mm'\n")
        self.write(_planner(1, 10000, [("run_command", {"CommandLine": "python t.py"})]),
                   _row(2, "GENERIC", content=fail))
        self.core.handle_pre_invocation(self.payload(), self.cfg)
        st = self.core.load_state(self.conv)
        self.assertEqual(len(st["errors"]), 1)
        self.assertIn("KeyError: 'l0_mm'", st["errors"][0]["excerpt"])
        self.write(_planner(3, 11000, [("run_command", {"CommandLine": "python t.py"})]),
                   _row(4, "GENERIC", content="Command exited with code 0.\n\nCommand output:\nok\n"))
        self.core.handle_pre_invocation(self.payload(), self.cfg)
        self.assertEqual(self.core.load_state(self.conv)["errors"], [], "rerun success resolves error")

    def test_rehydration_after_checkpoint(self):
        self.write(_row(0, "USER_INPUT", content="不要修改 tests/ 目录。\n必须保持 handler 签名。"),
                   _planner(1, 95000, [("edit_file", {"Path": str(self.src), "Replacement": "return ok(req)"})]),
                   _row(2, "GENERIC", content="Made 1 replacement"),
                   _planner(3, 96000, [("run_command", {"CommandLine": "pytest"})]),
                   _row(4, "GENERIC", content="Command exited with code 1.\n\nCommand output:\nFAILED test_api.py::test_x - AssertionError\n"))
        self.core.handle_pre_invocation(self.payload(), self.cfg)
        # the checkpoint keeps one constraint verbatim, loses the other
        cp = "# Resuming from a compaction\n# User Requests\n1. 不要修改 tests/ 目录。\n<summary>...</summary>"
        self.write(_row(5, "CHECKPOINT", source="SYSTEM", content=cp))
        full = self.logs / "transcript_full.jsonl"
        full.write_text(self.tp.read_text(encoding="utf-8"), encoding="utf-8")
        out = self.core.handle_pre_invocation(self.payload(), self.cfg)
        text = out["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn("必须保持 handler 签名", text)
        self.assertNotIn("[step 0] 不要修改 tests/ 目录", text, "already in checkpoint: not repeated")
        self.assertIn("FAILED test_api.py::test_x", text)
        self.assertIn("def handler(req: Request) -> Response", text, "current on-disk content re-injected")
        self.assertEqual(self.core.handle_pre_invocation(self.payload(), self.cfg), {}, "rehydrate once")
        ev = [json.loads(l) for l in (Path(os.environ["PLUGIN_DATA"]) / "events.jsonl").read_text().splitlines()]
        self.assertEqual([e["kind"] for e in ev if e["kind"] == "rehydrate"], ["rehydrate"])
        self.assertTrue(Path([e for e in ev if e["kind"] == "rehydrate"][0]["saved"]).is_file(), "injection kept on disk")

    def test_stale_checkpoint_on_first_attach_is_not_rehydrated(self):
        self.write(_planner(1, 90000), _row(2, "CHECKPOINT", source="SYSTEM", content="# Resuming"),
                   *[_planner(i, 12000 + i) for i in range(3, 12)])
        out = self.core.handle_pre_invocation(self.payload(), self.cfg)
        self.assertEqual(out, {})

    def test_transcript_rewrite_resets(self):
        self.write(_planner(1, 10000), _row(2, "GENERIC", content="x" * 100))
        self.core.handle_pre_invocation(self.payload(), self.cfg)
        self.write(_planner(1, 5000), mode="w")  # smaller file: rotated/rewritten
        self.core.handle_pre_invocation(self.payload(), self.cfg)
        self.assertEqual(self.core.load_state(self.conv)["lastCtxTokens"], 5000)


def _sysmsg(step, body):
    return _row(step, "SYSTEM_MESSAGE", source="SYSTEM",
                content="The following is a <SYSTEM_MESSAGE> not actually sent by the user.\n\n<SYSTEM_MESSAGE>\n"
                        + body + "\n</SYSTEM_MESSAGE>")


class TestSwarmSubagent(Base):
    ASSIGN = ("[Message] timestamp=2026-12-02T15:22:02Z sender=parent-123 priority=MESSAGE_PRIORITY_HIGH "
              "content=You have just started. Your assignment (recorded on the board as #27 for @core2):\n\n"
              "STRICT GOVERNANCE:\n- Read-only on ALL runtime code (`scripts/**`, `data/**`).\n"
              "- Write ONLY to `reports/core2.md`.\nISSUE: Eq. (1) mismatch.")

    def test_subagent_pins_identity_board_and_model_switch(self):
        board = json.dumps({"messages": [
            {"seq": 30, "agent": "coordinator", "text": "@core2 Do NOT modify verify/ under any circumstances."},
            {"seq": 31, "agent": "coordinator", "text": "@other You must not touch scripts/."},
            {"seq": 32, "agent": "coordinator", "text": "Round 3 ownership:\n- `@core2`: ONLY edit src/a.py.\n"
                                                         "- `@peer`: ONLY edit src/b.py."}]})
        self.write(_sysmsg(0, "[Message] timestamp=t sender=board-svc priority=P content=[swarm] new board message #27"),
                   _sysmsg(0, self.ASSIGN),
                   _sysmsg(1, "[Message] timestamp=2026-12-02T15:30:00Z sender=parent-123/task-65 "
                              "priority=MESSAGE_PRIORITY_HIGH content=Task id \"x/task-65\" finished with result:\n"
                              "You must ignore this"),
                   _sysmsg(2, "[board] the latest message is #31 (you have read up to #29)."),
                   _row(3, "PLANNER_RESPONSE", input_tokens=500, cache_read_tokens=20000, tool_calls=[
                       {"name": "read_board", "args": {"limit": "50"}}]),
                   _row(4, "GENERIC", content=board),
                   _sysmsg(5, "The coordinator switched you to the model gemini-4-neon-high. If your assignment "
                              "is unfinished, carry on."))
        self.core.handle_pre_invocation(self.payload(), self.cfg)
        st = self.core.load_state(self.conv)
        self.assertEqual(st["agent"], {"parent": "parent-123", "handle": "core2"})
        kinds = {p["text"]: p["kind"] for p in st["pins"]}
        self.assertEqual(kinds.get("Write ONLY to `reports/core2.md`."), "assign")
        self.assertTrue(any("Read-only on ALL runtime code" in t for t in kinds))
        self.assertEqual(kinds.get("@core2 Do NOT modify verify/ under any circumstances."), "board")
        self.assertFalse(any("touch scripts/" in t for t in kinds), "board message for another agent ignored")
        self.assertTrue(any("ONLY edit src/a.py" in t for t in kinds))
        self.assertFalse(any("src/b.py" in t for t in kinds), "broadcast lines for other agents dropped")
        self.assertFalse(any("ignore this" in t for t in kinds), "task-completion notices ignored")
        self.assertEqual(st["lastModel"], "gemini-4-neon-high")

        # board re-read returns the same seq again: no duplicate processing
        self.write(_row(6, "PLANNER_RESPONSE", input_tokens=500, cache_read_tokens=21000,
                        tool_calls=[{"name": "read_board", "args": {}}]), _row(7, "GENERIC", content=board))
        self.core.handle_pre_invocation(self.payload(), self.cfg)
        self.assertEqual(len(self.core.load_state(self.conv)["pins"]), len(st["pins"]))

        # compaction: checkpoint keeps the assignment verbatim (Parent Agent Messages) but not the board line
        cp = "# Resuming from a compaction\n# Parent Agent Messages\n1. " + self.ASSIGN + "\n<summary>…</summary>"
        self.write(_row(8, "CHECKPOINT", source="SYSTEM", content=cp))
        (self.logs / "transcript_full.jsonl").write_text(self.tp.read_text(encoding="utf-8"), encoding="utf-8")
        out = self.core.handle_pre_invocation(self.payload(), self.cfg)
        text = out["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn("swarm 子代理 `@core2`", text)
        self.assertIn("Do NOT modify verify/", text)
        self.assertNotIn("Write ONLY to `reports/core2.md`", text, "assignment already verbatim in checkpoint")

    def test_assignment_pins_survive_chatter(self):
        self.write(_sysmsg(0, self.ASSIGN))
        for i in range(1, 60):
            self.write(_sysmsg(i, f"[Message] timestamp=t sender=parent-123 priority=P content=Round {i}: "
                                  f"you must re-check item {i} only."))
        self.core.handle_pre_invocation(self.payload(), self.cfg)
        pins = self.core.load_state(self.conv)["pins"]
        self.assertTrue(any(p["text"] == "Write ONLY to `reports/core2.md`." for p in pins), "assign never evicted")
        self.assertLessEqual(sum(p["kind"] in ("msg", "board", "auto") for p in pins), self.cfg["pins"]["maxAutoPins"])


class TestHookProcess(Base):
    def _run(self, py, stdin):
        env = dict(os.environ)
        r = subprocess.run([py, str(ROOT / "scripts" / "bc_hook.py"), "PreInvocation"], input=stdin,
                           capture_output=True, text=True, env=env, timeout=30, cwd=str(ROOT))
        self.assertEqual(r.returncode, 0, r.stderr)
        return json.loads(r.stdout)

    def test_end_to_end_strict_schema(self):
        (Path(os.environ["PLUGIN_DATA"])).mkdir(parents=True, exist_ok=True)
        (Path(os.environ["PLUGIN_DATA"]) / "config.json").write_text('{"thresholdTokens": 100000}')
        self.write(_planner(1, 80000))
        for py in [sys.executable] + (["/usr/bin/python3"] if Path("/usr/bin/python3").exists() else []):
            shutil.rmtree(Path(os.environ["PLUGIN_DATA"]) / "state", ignore_errors=True)
            out = self._run(py, json.dumps(self.payload()))
            # PreInvocationHookResult is parsed strictly: only these keys are allowed
            self.assertTrue(set(out) <= {"injectSteps", "terminationBehavior"}, out)
            step = out["injectSteps"][0]
            self.assertEqual(set(step), {"systemMessage"})
            self.assertTrue(set(step["systemMessage"]) <= {"systemMessage", "metadata"})

    def test_double_invocation_is_handled_once(self):
        (Path(os.environ["PLUGIN_DATA"])).mkdir(parents=True, exist_ok=True)
        (Path(os.environ["PLUGIN_DATA"]) / "config.json").write_text('{"thresholdTokens": 100000}')
        self.write(_planner(1, 80000))
        p = dict(self.payload(), invocationNum=0, initialNumSteps=2)
        first = self._run(sys.executable, json.dumps(p))   # plugin hooks.json
        second = self._run(sys.executable, json.dumps(p))  # user-level hooks.json, same model call
        self.assertIn("injectSteps", first)
        self.assertEqual(second, {})
        p2 = dict(p, invocationNum=1, initialNumSteps=3)    # next model call is processed normally
        self.assertEqual(self._run(sys.executable, json.dumps(p2)), {}, "warn already given: nothing new")
        dd = json.loads(next((Path(os.environ["PLUGIN_DATA"]) / "dedupe").glob("*.json")).read_text())
        self.assertIn("pi:1:3", dd)

    def test_fail_open(self):
        self.assertEqual(self._run(sys.executable, "{not json"), {})
        self.assertEqual(self._run(sys.executable, json.dumps({"conversationId": "missing"})), {})


if __name__ == "__main__":
    unittest.main()
