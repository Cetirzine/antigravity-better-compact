#!/usr/bin/env python3
"""Antigravity hook entry for better-compact. Always fails open: prints valid JSON, exits 0."""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))


_TRACE_DIR = Path.home() / ".gemini" / "antigravity" / "plugin_data" / "better-compact"


def _trace(event: str, raw: str) -> None:
    """Opt-in probe (touch trace.on): records every hook invocation before any plugin logic runs."""
    try:
        if not (_TRACE_DIR / "trace.on").exists():
            return
        try:
            conv = json.loads(raw).get("conversationId", "?")
        except Exception:
            conv = "unparsable"
        rec = {"ts": time.strftime("%Y-%m-%dT%H:%M:%S"), "event": event, "conv": conv,
               "PLUGIN_DATA": os.environ.get("PLUGIN_DATA"), "PLUGIN_ROOT": os.environ.get("PLUGIN_ROOT"),
               "cwd": os.getcwd(), "python": sys.executable}
        with (_TRACE_DIR / "trace.jsonl").open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception:
        pass


def _already_handled(core, event: str, payload: dict) -> bool:
    """The same model call can reach us twice (plugin hooks.json + user-level ~/.gemini/config/hooks.json,
    the latter being the only one swarm subagents inherit). Handle each invocation once."""
    conv = payload.get("conversationId")
    if not conv:
        return False
    if event == "PreInvocation":
        if "invocationNum" not in payload and "initialNumSteps" not in payload:
            return False
        key = f"pi:{payload.get('invocationNum')}:{payload.get('initialNumSteps')}"
    elif event == "SessionStart":
        key = "ss"
    else:
        return False
    path = core.data_dir() / "dedupe" / (core.state_path(conv).stem + ".json")
    now = time.time()
    try:
        seen = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
    except Exception:
        seen = {}
    seen = {k: t for k, t in seen.items() if now - t < 120 or k == "ss"}
    if key in seen:
        return True
    seen[key] = now
    try:
        core.atomic_write(path, json.dumps(seen))
    except Exception:
        pass
    return False


def main() -> int:
    event = sys.argv[1] if len(sys.argv) > 1 else ""
    out: dict = {}
    t0 = time.monotonic()
    try:
        import bc_core as core

        raw = sys.stdin.read()
        _trace(event, raw)
        payload = json.loads(raw) if raw.strip() else {}
        event = payload.get("hookEventName") or event
        cfg = core.load_config()
        if os.environ.get("BETTER_COMPACT_DISABLED") == "1" or not cfg.get("enabled", True):
            sys.stdout.write("{}\n")
            return 0
        if _already_handled(core, event, payload):
            sys.stdout.write("{}\n")
            return 0
        if cfg.get("debugPayload"):
            core.atomic_write(core.data_dir() / "debug" / f"{event}-last.json", raw)
        if event == "PreInvocation":
            out = core.handle_pre_invocation(payload, cfg)
        elif event == "SessionStart":
            out = core.handle_session_start(payload, cfg)
        ms = int((time.monotonic() - t0) * 1000)
        if ms > 800:
            core.log_event({"kind": "slow_hook", "event": event, "ms": ms})
    except Exception as exc:  # never break the agent loop
        try:
            import traceback

            import bc_core as core

            core.log_event({"kind": "hook_error", "event": event, "error": repr(exc),
                            "trace": traceback.format_exc()[-2000:]})
        except Exception:
            pass
        out = {}
    sys.stdout.write(json.dumps(out, ensure_ascii=False) + "\n")
    sys.stdout.flush()
    return 0


if __name__ == "__main__":
    sys.exit(main())
