#!/usr/bin/env python3
"""Register better-compact in the user-level hooks file (~/.gemini/config/hooks.json).

Why: Antigravity 2.39 swarm workers do not run plugin hooks (runsAgentPluginsHooks) but do inherit
user hooks (specInheritsUserHooks). Verified live: 9 subagent model calls, 0 plugin-hook invocations.
The plugin's own hooks.json stays in place for main conversations; bc_hook.py de-duplicates the
double invocation there.

  python3 user_hooks.py install | uninstall | status
"""

from __future__ import annotations

import json
import shutil
import sys
import time
from pathlib import Path

KEY = "better-compact-swarm"
HOOKS = Path.home() / ".gemini" / "config" / "hooks.json"
SCRIPT = Path(__file__).resolve().parent / "bc_hook.py"


def _entry() -> dict:
    cmd = f'python3 "{SCRIPT}"'
    return {
        "enabled": True,
        "SessionStart": [{"type": "command", "command": f"{cmd} SessionStart", "timeout": 5}],
        "PreInvocation": [{"type": "command", "command": f"{cmd} PreInvocation", "timeout": 10}],
    }


def _load() -> dict:
    if not HOOKS.is_file():
        return {}
    data = json.loads(HOOKS.read_text(encoding="utf-8"))  # refuse to touch a file we cannot parse
    if not isinstance(data, dict):
        raise SystemExit(f"{HOOKS} is not a JSON object; not modifying it")
    return data


def _write(data: dict) -> None:
    if HOOKS.is_file():
        backup = HOOKS.with_name(f"hooks.json.bak-{time.strftime('%Y%m%d-%H%M%S')}")
        shutil.copy2(HOOKS, backup)
        print(f"backup: {backup}")
    if not data:
        HOOKS.unlink(missing_ok=True)
        print(f"removed empty {HOOKS}")
        return
    HOOKS.parent.mkdir(parents=True, exist_ok=True)
    tmp = HOOKS.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(HOOKS)
    print(f"wrote {HOOKS}")


def main() -> int:
    action = sys.argv[1] if len(sys.argv) > 1 else "status"
    data = _load()
    if action == "install":
        data[KEY] = _entry()
        _write(data)
    elif action == "uninstall":
        if KEY in data:
            del data[KEY]
            _write(data)
        else:
            print("not installed")
    present = KEY in _load()
    print(f"{KEY} in {HOOKS}: {'installed' if present else 'absent'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
