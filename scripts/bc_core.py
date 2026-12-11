"""better-compact core: deterministic context-compaction guard for Google Antigravity.

Stdlib only, Python >= 3.9 (the app may resolve /usr/bin/python3).

Pipeline (all driven from PreInvocation, no extra model calls):
  1. Incrementally parse the conversation transcript (byte offset kept in state).
  2. Extract durable facts: user constraints (verbatim), explicit pins, edited/read files,
     failing commands with raw error excerpts, context-token usage, CHECKPOINT steps.
  3. Watermarks: at warnPct ask the model to refresh a handoff file (PreCompact analogue);
     at critPct inject compaction directives (Codex compact_prompt analogue).
  4. After a new CHECKPOINT: re-inject constraints, handoff, open errors and the current
     on-disk content of the hottest files (Claude Code post-compact re-read analogue).
"""

from __future__ import annotations

import datetime as _dt
import hashlib
import json
import os
import re
import statistics
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

PLUGIN_NAME = "better-compact"
STATE_VERSION = 4
HANDOFF_NAME = "better_compact_handoff.md"

DEFAULT_CONFIG: Dict[str, Any] = {
    "enabled": True,
    # "auto" = calibrated from this machine's past CHECKPOINT steps (bc.py calibrate),
    # falling back to fallbackThresholdTokens. Or set an integer.
    "thresholdTokens": "auto",
    "modelThresholds": {},  # e.g. {"gemini-*flash*": 256000}; glob on the model id, beats calibration
    "fallbackThresholdTokens": 512000,
    "warnPct": 0.70,
    "critPct": 0.88,
    "userGauge": True,
    "compactDirectives": "",
    "rehydrate": {
        "enabled": True,
        "maxFiles": 5,
        "perFileTokens": 6000,
        "totalTokens": 30000,
        "includeReadOnlyFiles": True,
        "maxFileBytes": 2000000,
    },
    "pins": {"maxAutoPins": 40, "maxPinChars": 6000, "maxLineChars": 400, "maxAssignPins": 25},
    "errors": {"maxOpen": 4, "excerptChars": 3000, "maxAgeSteps": 300},
    "debugPayload": False,
}

# Constraint cues (Chinese + English). Matched per sentence/line of user input.
_CONSTRAINT_RE = re.compile(
    r"(不要|不能|不准|不许|不得|禁止|禁改|严禁|切勿|千万别|别动|别改|勿|必须|务必|一定要|只能|只允许|"
    r"保留|保持|红线|约束|规则|要求|\bnever\b|\bdon'?t\b|\bdo not\b|\bmust\b|\bmust not\b|\bavoid\b|"
    r"\bonly\b|\balways\b|\bkeep\b|\bpreserve\b|\bforbidden\b|\bno\s+\w+ing\b)",
    re.IGNORECASE,
)
# question forms that contain a cue word but are not constraints ("能不能…？", "要不要…")
_NOT_CONSTRAINT_RE = re.compile(r"能不能|可不可以|要不要|是不是|会不会|行不行")
_PIN_RE = re.compile(r"^\s*(?:PIN\s*[:：]|📌|钉住\s*[:：]|记住\s*[:：]|#pin\b)\s*(.+)$", re.IGNORECASE)
# swarm / subagent messages delivered as SYSTEM_MESSAGE steps
_AGENT_MSG_RE = re.compile(r"\[Message\] timestamp=(\S+) sender=(\S+) priority=(\S+) content=(.*?)(?:\n</SYSTEM_MESSAGE>|\Z)", re.S)
_HANDLE_RE = re.compile(r"for @([\w.-]+)\)|You are `([\w.-]+)`")
_MODEL_SWITCH_RE = re.compile(r"switched you to the model ([\w.-]*[\w-])")
_EVICTABLE = {"auto", "msg", "board"}
_EXIT_RE = re.compile(r"Command exited with code (-?\d+)")
_FULL_OUT_RE = re.compile(r"full output in a file at file://(\S+?output\.txt)")
_ERRLINE_RE = re.compile(
    r"(Traceback|Error|ERROR|Exception|FAILED|FAIL\b|failed|error:|panic|AssertionError|assert|"
    r"Segmentation fault|undefined reference|cannot find|not found|No such file|✗|×)"
)
# system-appended blocks inside USER_INPUT (metadata, settings changes): drop with their content
_SYS_BLOCK_RE = re.compile(r"<(ADDITIONAL_METADATA|USER_SETTINGS_CHANGE|[A-Z_]*METADATA[A-Z_]*)>.*?</\1>", re.S)
_TAG_RE = re.compile(r"</?USER_REQUEST>")
_EDIT_TOOLS = {"edit_file", "write_file", "replace_file_content", "multi_replace_file_content",
               "write_to_file", "mcp_agy-fast_fast_apply_edits"}
_READ_TOOLS = {"read_file", "view_file"}


# ----------------------------------------------------------------------------- utils

def now_iso() -> str:
    return _dt.datetime.now().astimezone().isoformat(timespec="seconds")


def est_tokens(text: str) -> int:
    """Cheap tokenizer-free estimate: ~4 chars/token ASCII, ~1.5 chars/token CJK & others."""
    if not text:
        return 0
    non_ascii = sum(1 for ch in text if ord(ch) > 127)
    return int((len(text) - non_ascii) / 4 + non_ascii / 1.5) + 1


def clip_tokens(text: str, max_tokens: int) -> Tuple[str, bool]:
    if est_tokens(text) <= max_tokens:
        return text, False
    lo, hi = 0, len(text)
    while lo < hi:  # binary search on prefix length
        mid = (lo + hi + 1) // 2
        if est_tokens(text[:mid]) <= max_tokens:
            lo = mid
        else:
            hi = mid - 1
    cut = text.rfind("\n", 0, lo)
    return text[: cut if cut > lo * 0.6 else lo], True


def unquote_arg(v: Any) -> Any:
    """Antigravity transcripts store tool args as JSON-encoded strings ("\"/path\"")."""
    if isinstance(v, str) and len(v) >= 2 and v[0] in "\"[{" and v[-1] in "\"]}":
        try:
            return json.loads(v)
        except Exception:
            return v
    return v


def deep_merge(base: Dict[str, Any], over: Dict[str, Any]) -> Dict[str, Any]:
    out = dict(base)
    for k, v in over.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = deep_merge(out[k], v)
        else:
            out[k] = v
    return out


def atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".tmp-")
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(text)
    os.replace(tmp, path)


def plugin_root() -> Path:
    return Path(os.environ.get("PLUGIN_ROOT") or Path(__file__).resolve().parent.parent)


def data_dir() -> Path:
    cands = []
    if os.environ.get("PLUGIN_DATA"):
        cands.append(Path(os.environ["PLUGIN_DATA"]))
    cands.append(Path.home() / ".gemini" / "antigravity" / "plugin_data" / PLUGIN_NAME)
    cands.append(Path(tempfile.gettempdir()) / f"{PLUGIN_NAME}-{os.getuid()}")
    for c in cands:
        try:
            c.mkdir(parents=True, exist_ok=True)
            return c
        except OSError:
            continue
    return Path(tempfile.gettempdir())


def load_config() -> Dict[str, Any]:
    cfg = dict(DEFAULT_CONFIG)
    for p in (plugin_root() / "config.json", data_dir() / "config.json"):
        try:
            if p.is_file():
                user = json.loads(p.read_text(encoding="utf-8"))
                if isinstance(user, dict):
                    cfg = deep_merge(cfg, user)
        except Exception as exc:  # broken user config must never break the agent
            log_event({"kind": "config_error", "path": str(p), "error": str(exc)})
    return cfg


def log_event(ev: Dict[str, Any]) -> None:
    try:
        ev = dict(ev)
        ev.setdefault("ts", now_iso())
        p = data_dir() / "events.jsonl"
        if p.is_file() and p.stat().st_size > 5_000_000:
            p.replace(p.with_suffix(".jsonl.1"))
        with p.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(ev, ensure_ascii=False) + "\n")
    except Exception:
        pass


def save_injection(conv: str, step: int, kind: str, text: str) -> str:
    try:
        p = data_dir() / "injections" / conv / f"{step:06d}-{kind}.md"
        atomic_write(p, text)
        return str(p)
    except Exception:
        return ""


# ----------------------------------------------------------------------------- paths

def antigravity_home() -> Path:
    return Path(os.environ.get("ANTIGRAVITY_APP_DATA_DIR") or (Path.home() / ".gemini" / "antigravity"))


def resolve_transcript(payload: Dict[str, Any]) -> Optional[Path]:
    tp = payload.get("transcriptPath")
    if tp and Path(tp).is_file():
        return Path(tp)
    conv = payload.get("conversationId")
    if conv:
        p = antigravity_home() / "brain" / conv / ".system_generated" / "logs" / "transcript.jsonl"
        if p.is_file():
            return p
    return None


def full_transcript_for(tpath: Path) -> Path:
    return tpath.with_name("transcript_full.jsonl")


def artifact_dir(payload: Dict[str, Any], tpath: Optional[Path]) -> Optional[Path]:
    ad = payload.get("artifactDirectoryPath")
    if ad:
        return Path(ad)
    if tpath is not None:  # brain/<id>/.system_generated/logs/transcript.jsonl
        return tpath.parent.parent.parent
    return None


# ----------------------------------------------------------------------------- state

def new_state() -> Dict[str, Any]:
    return {
        "v": STATE_VERSION,
        "offset": 0,
        "inode": None,
        "pending": [],            # tool calls awaiting their result step
        "lastCtxTokens": 0,
        "tokensSinceCall": 0,     # estimate of steps appended after last model call
        "maxCtxTokens": 0,
        "lastModel": "",
        "lastStep": -1,
        "checkpoints": [],        # [{"step":..,"preTokens":..}]
        "rehydratedCheckpoint": -1,
        "notices": {},            # watermark bucket -> step
        "firstRequest": "",
        "lastRequest": "",
        "pins": [],               # [{"text","step","kind"}]
        "files": {},              # path -> {edits,reads,lastStep,lastEditStep,snippet}
        "errors": [],             # open errors
        "cmdLast": {},            # cmd hash -> exit code
        "agent": {},              # swarm subagent identity: {"handle","parent"}
        "boardSeen": [],          # board message seq numbers already processed
    }


def state_path(conv: str) -> Path:
    safe = re.sub(r"[^A-Za-z0-9_.-]", "_", conv)[:80] or "unknown"
    return data_dir() / "state" / f"{safe}.json"


def load_state(conv: str) -> Dict[str, Any]:
    p = state_path(conv)
    try:
        if p.is_file():
            st = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(st, dict) and st.get("v") == STATE_VERSION:
                return st
    except Exception:
        pass
    return new_state()


def save_state(conv: str, st: Dict[str, Any]) -> None:
    try:
        atomic_write(state_path(conv), json.dumps(st, ensure_ascii=False))
    except Exception as exc:
        log_event({"kind": "state_write_error", "conv": conv, "error": str(exc)})


# ----------------------------------------------------------------------------- extraction

def _clean_user_text(text: str) -> str:
    return _TAG_RE.sub("", _SYS_BLOCK_RE.sub("", text or "")).strip()


def extract_pins(text: str, step: int, cfg: Dict[str, Any], kind: str = "auto",
                 line_scale: int = 1) -> List[Dict[str, Any]]:
    """Return verbatim constraint sentences and explicit pins from one user/parent message."""
    out: List[Dict[str, Any]] = []
    max_line = int(cfg["pins"]["maxLineChars"]) * line_scale
    in_code = False
    for raw in text.splitlines():
        line = raw.strip()
        if line.startswith("```"):
            in_code = not in_code
            continue
        if in_code or not line:
            continue
        m = _PIN_RE.match(line)
        if m:
            out.append({"text": m.group(1).strip()[:1000], "step": step, "kind": "explicit"})
            continue
        # skip pasted logs / stack traces / paths-only lines
        if len(line) > max_line * 3 or line.startswith(("File \"", "at ", "Traceback", "$ ", ">>>")):
            continue
        for sent in re.split(r"(?<=[。！？!?；;])\s*|(?<=\.)\s+(?=[A-Z])", line):
            s = sent.strip(" -*•\t")
            probe = _NOT_CONSTRAINT_RE.sub("", s)
            if 4 <= len(s) <= max_line and _CONSTRAINT_RE.search(probe):
                out.append({"text": s, "step": step, "kind": kind})
    return out


def _norm(s: str) -> str:
    return re.sub(r"\s+", " ", s).strip().lower()


def add_pins(st: Dict[str, Any], new: List[Dict[str, Any]], cfg: Dict[str, Any]) -> None:
    seen = {_norm(p["text"]) for p in st["pins"]}
    for p in new:
        k = _norm(p["text"])
        if k and k not in seen:
            st["pins"].append(p)
            seen.add(k)
    # enforce budgets: explicit pins are never evicted; drop oldest auto pins first
    max_auto = int(cfg["pins"]["maxAutoPins"])
    max_chars = int(cfg["pins"]["maxPinChars"])
    assigns = [p for p in st["pins"] if p["kind"] == "assign"]
    for extra in assigns[int(cfg["pins"].get("maxAssignPins", 25)):]:  # assignment pins: keep the first N
        st["pins"].remove(extra)
    autos = [p for p in st["pins"] if p["kind"] in _EVICTABLE]
    while len(autos) > max_auto or (autos and sum(len(p["text"]) for p in st["pins"]) > max_chars):
        victim = autos.pop(0)
        st["pins"].remove(victim)


def _error_excerpt(content: str, excerpt_chars: int) -> str:
    body = content
    m = _FULL_OUT_RE.search(content)
    if m:  # prefer the untruncated output saved by Antigravity
        try:
            fp = Path(m.group(1))
            if fp.is_file() and fp.stat().st_size < 50_000_000:
                body = fp.read_text(encoding="utf-8", errors="replace")
        except Exception:
            pass
    i = body.find("Command output:")
    if i >= 0:
        body = body[i + len("Command output:"):]
    lines = body.strip("\n").splitlines()
    # keep error-signal lines (with 2 lines of context) + the tail, verbatim
    keep = set()
    for idx, ln in enumerate(lines):
        if _ERRLINE_RE.search(ln):
            keep.update(range(max(0, idx - 2), min(len(lines), idx + 3)))
    tail_start = max(0, len(lines) - 12)
    keep.update(range(tail_start, len(lines)))
    out, prev = [], -2
    for idx in sorted(keep):
        if idx != prev + 1:
            out.append("…")
        out.append(lines[idx])
        prev = idx
    text = "\n".join(out).strip()
    if len(text) > excerpt_chars:  # keep the end: final errors/summary matter most
        text = "…" + text[-excerpt_chars:]
    return text


def _cmd_key(cmd: str) -> str:
    return hashlib.sha1(cmd.strip().encode("utf-8")).hexdigest()[:12]


def _touch_file(st: Dict[str, Any], path: str, step: int, edit: bool, snippet: str = "") -> None:
    if not path or not path.startswith("/"):
        return
    f = st["files"].setdefault(path, {"edits": 0, "reads": 0, "lastStep": -1, "lastEditStep": -1, "snippet": ""})
    f["lastStep"] = step
    if edit:
        f["edits"] += 1
        f["lastEditStep"] = step
        if snippet:
            f["snippet"] = snippet[:300]
    else:
        f["reads"] += 1
    if len(st["files"]) > 400:  # bound state size: forget the coldest
        coldest = sorted(st["files"].items(), key=lambda kv: kv[1]["lastStep"])[:100]
        for k, _ in coldest:
            st["files"].pop(k, None)


def _edit_snippet(args: Dict[str, Any]) -> str:
    rep = unquote_arg(args.get("Replacement"))
    if isinstance(rep, str) and rep.strip():
        return rep
    edits = unquote_arg(args.get("Edits"))
    if isinstance(edits, list) and edits:
        last = edits[-1]
        if isinstance(last, dict):
            for k in ("Replacement", "replacement", "new_text", "NewText"):
                if isinstance(last.get(k), str):
                    return last[k]
    content = unquote_arg(args.get("Content"))
    return content[:300] if isinstance(content, str) else ""


def _process_agent_message(st: Dict[str, Any], content: str, step: int, cfg: Dict[str, Any]) -> None:
    """Swarm subagents get their task and constraints from parent/peer messages, not USER_INPUT."""
    m = _MODEL_SWITCH_RE.search(content)
    if m:
        st["lastModel"] = m.group(1)
        return
    m = _AGENT_MSG_RE.search(content)
    if not m:
        return
    sender, body = m.group(2), m.group(4)
    if "/task-" in sender or body.startswith("Task id"):  # background-task completion notices
        return
    if re.match(r"\[(swarm|board|quota)\]", body):  # board/quota service notifications
        return
    if st.get("userSeen"):
        # main / coordinator conversation: these are child reports, not instructions for us
        return
    agent = st.setdefault("agent", {})
    first = not agent.get("parent") and ("Your assignment" in body or bool(_HANDLE_RE.search(body))
                                         or not st.get("firstRequest"))
    if first:
        agent["parent"] = sender
        h = _HANDLE_RE.search(body)
        if h:
            agent["handle"] = h.group(1) or h.group(2)
        if not st["firstRequest"]:
            st["firstRequest"] = body[:1500]
    st["lastRequest"] = body[:1500]
    kind = "assign" if first else "msg"
    add_pins(st, extract_pins(body, step, cfg, kind=kind, line_scale=2 if first else 1), cfg)


def _process_board(st: Dict[str, Any], content: str, step: int, cfg: Dict[str, Any]) -> None:
    """Pick constraints out of swarm board messages addressed to this agent (@handle)."""
    handle = (st.get("agent") or {}).get("handle")
    i = content.find("{")
    if not handle or i < 0:
        return
    try:
        data = json.loads(content[i: content.rfind("}") + 1])
    except Exception:
        return
    seen = set(st.get("boardSeen") or [])
    for msg in data.get("messages") or []:
        if not isinstance(msg, dict):
            continue
        seq, text = msg.get("seq"), msg.get("text") or msg.get("content") or ""
        if seq in seen or not isinstance(text, str) or f"@{handle}" not in text:
            continue
        seen.add(seq)
        mentions = set(re.findall(r"@([\w.-]*[\w-])", text)) - {"coordinator"}
        if not (text.lstrip("`* ").startswith(f"@{handle}") or mentions <= {handle}):
            # broadcast addressing several agents: keep only the lines that name this agent
            text = "\n".join(ln for ln in text.splitlines() if f"@{handle}" in ln)
        add_pins(st, extract_pins(text, step, cfg, kind="board"), cfg)
    st["boardSeen"] = sorted(s for s in seen if isinstance(s, int))[-500:]


def process_row(st: Dict[str, Any], r: Dict[str, Any], cfg: Dict[str, Any], tpath: Optional[Path]) -> None:
    t = r.get("type")
    step = r.get("step_index", -1)
    if isinstance(step, int):
        st["lastStep"] = max(st["lastStep"], step)
    content = r.get("content") or ""

    if t == "PLANNER_RESPONSE":
        ctx = int(r.get("input_tokens") or 0) + int(r.get("cache_read_tokens") or 0)
        prev = st["lastCtxTokens"]
        if ctx and prev >= 200000 and ctx < 0.35 * prev:
            # compaction without a visible CHECKPOINT row (format drift): token cliff fallback
            st["checkpoints"].append({"step": step, "preTokens": prev, "synthetic": True})
            st["notices"] = {}
        if ctx:
            st["lastCtxTokens"] = ctx
            st["maxCtxTokens"] = max(st["maxCtxTokens"], ctx)
            st["tokensSinceCall"] = est_tokens(json.dumps(r.get("tool_calls") or []))
        st["lastModel"] = r.get("model") or "?"  # calibration buckets unnamed models as "?"
        st["pending"] = [
            {"name": tc.get("name"), "args": {k: unquote_arg(v) for k, v in (tc.get("args") or {}).items()
                                              if k in ("Path", "TargetFile", "CommandLine", "Replacement",
                                                       "Edits", "Content")}}
            for tc in (r.get("tool_calls") or [])
        ]
        # trim big edit payloads kept in pending
        for tc in st["pending"]:
            a = tc["args"]
            snip = _edit_snippet(a)
            for k in ("Replacement", "Edits", "Content"):
                a.pop(k, None)
            if snip:
                a["_snippet"] = snip[:300]
        return

    if t == "CHECKPOINT":
        if not any(c["step"] == step for c in st["checkpoints"]):
            st["checkpoints"].append({"step": step, "preTokens": st["lastCtxTokens"]})
            st["notices"] = {}
            st["lastCtxTokens"] = est_tokens(content)
            st["tokensSinceCall"] = 0
        st["pending"] = []
        return

    st["tokensSinceCall"] += est_tokens(content)

    if t == "USER_INPUT":
        if not (st.get("agent") or {}).get("parent"):
            st["userSeen"] = True
        text = _clean_user_text(content)
        if not st["firstRequest"]:
            st["firstRequest"] = text[:1500]
        st["lastRequest"] = text[:1500]
        add_pins(st, extract_pins(text, step, cfg), cfg)
        return

    if t == "SYSTEM_MESSAGE":
        _process_agent_message(st, content, step, cfg)
        return

    if t == "ERROR_MESSAGE" or not st["pending"]:
        return

    tc = st["pending"].pop(0)
    name, args = tc.get("name") or "", tc.get("args") or {}
    path = args.get("Path") or args.get("TargetFile") or ""
    if not isinstance(path, str):
        path = ""
    if name in _EDIT_TOOLS and r.get("status") == "DONE":
        _touch_file(st, path, step, True, args.get("_snippet", ""))
    elif name in _READ_TOOLS and r.get("status") == "DONE":
        _touch_file(st, path, step, False)
    elif name.endswith("read_board") and r.get("status") == "DONE":
        _process_board(st, content, step, cfg)
    elif name == "run_command":
        cmd = args.get("CommandLine") if isinstance(args.get("CommandLine"), str) else ""
        m = _EXIT_RE.search(content)
        if not cmd or not m:
            return
        code = int(m.group(1))
        key = _cmd_key(cmd)
        st["cmdLast"][key] = code
        if len(st["cmdLast"]) > 500:
            st["cmdLast"] = dict(list(st["cmdLast"].items())[-300:])
        # a later success of the same command resolves earlier failures
        st["errors"] = [e for e in st["errors"] if e["key"] != key]
        if code != 0:
            st["errors"].append({
                "key": key, "step": step, "cmd": cmd[:600], "exit": code,
                "excerpt": _error_excerpt(content, int(cfg["errors"]["excerptChars"])),
            })
            st["errors"] = st["errors"][-int(cfg["errors"]["maxOpen"]):]
    # failures of one-off commands are never "resolved" by a rerun: let them age out
    max_age = int(cfg["errors"].get("maxAgeSteps", 300))
    if st["errors"] and isinstance(step, int):
        st["errors"] = [e for e in st["errors"] if step - e["step"] <= max_age]


def scan_transcript(st: Dict[str, Any], tpath: Path, cfg: Dict[str, Any]) -> int:
    """Parse new complete lines since the stored offset. Returns number of rows processed."""
    try:
        stat = tpath.stat()
    except OSError:
        return 0
    if st.get("inode") not in (None, stat.st_ino) or stat.st_size < st["offset"]:
        keep_rehyd = st.get("rehydratedCheckpoint", -1)
        st.clear()
        st.update(new_state())
        st["rehydratedCheckpoint"] = keep_rehyd
    st["inode"] = stat.st_ino
    st["transcript"] = str(tpath)
    n = 0
    with tpath.open("rb") as fh:
        fh.seek(st["offset"])
        data = fh.read()
    end = data.rfind(b"\n")
    if end < 0:
        return 0
    for raw in data[: end + 1].splitlines():
        if not raw.strip():
            continue
        try:
            row = json.loads(raw)
        except Exception:
            continue
        if isinstance(row, dict):
            process_row(st, row, cfg, tpath)
            n += 1
    st["offset"] += end + 1
    return n


# ----------------------------------------------------------------------------- threshold

def calibration_path() -> Path:
    return data_dir() / "calibration.json"


_EFFORT_SUFFIX_RE = re.compile(r"-(minimal|extra-low|low|medium|high|xhigh|max)$")

# Priors used only when this machine has no samples for a model or its family. Evidence:
# - Antigravity clamped every model to 256,000 (GetCheckpointConfig 0x3E800, antigravity-cli#1432, Nov 2026);
# - mid-Nov 2026 a server-side config raised Gemini 4 Argon/Carbon/Hydrogen to 512,000 (antigravity-cli#1586);
# - local data: Gemini 4 Neon/Carbon/Hydrogen ~510K since 2026-11-20, Gemini 3.8 Flash ~256K on 2026-11-24/25.
THRESHOLD_PRIORS = [("gemini-*flash*", 256000), ("gemini-4-*", 512000), ("gemini-pro-orchestrator*", 512000)]


def model_family(model: str) -> str:
    """gemini-4-hydrogen-low -> gemini-4-hydrogen (thinking level does not change the threshold)."""
    return _EFFORT_SUFFIX_RE.sub("", model or "")


def _summ(vals: List[int], recent: int) -> Dict[str, Any]:
    tail = vals[-recent:]  # samples are time-ordered: the newest ones follow server-side changes
    return {"n": len(vals), "nRecent": len(tail), "median": int(statistics.median(tail))}


def calibrate(brain: Optional[Path] = None, write: bool = True, recent: int = 10) -> Dict[str, Any]:
    """Learn auto-compaction thresholds from CHECKPOINT steps on this machine.

    Per model and per family, only the `recent` newest samples count, so an old regime
    (e.g. the 256K clamp before mid-Nov 2026) does not drag the estimate down."""
    brain = brain or (antigravity_home() / "brain")
    samples: List[Dict[str, Any]] = []
    for tp in brain.glob("*/.system_generated/logs/transcript.jsonl"):
        try:
            with tp.open("rb") as fh:
                prev_ctx, prev_model = 0, ""
                for raw in fh:
                    if b'"PLANNER_RESPONSE"' in raw[:200]:
                        try:
                            r = json.loads(raw)
                        except Exception:
                            continue
                        c = int(r.get("input_tokens") or 0) + int(r.get("cache_read_tokens") or 0)
                        if c:
                            prev_ctx, prev_model = c, r.get("model", "")
                    elif b'"CHECKPOINT"' in raw[:200] and prev_ctx:
                        try:
                            when = json.loads(raw).get("created_at", "")
                        except Exception:
                            when = ""
                        samples.append({"conv": tp.parts[-4], "preTokens": prev_ctx,
                                        "model": prev_model or "?", "at": when})
        except OSError:
            continue
    samples.sort(key=lambda x: x["at"])
    res: Dict[str, Any] = {"ts": now_iso(), "samples": len(samples), "recentPerKey": recent}
    if samples:
        by_m: Dict[str, List[int]] = {}
        by_f: Dict[str, List[int]] = {}
        for x in samples:
            by_m.setdefault(x["model"], []).append(x["preTokens"])
            if x["model"] != "?":
                by_f.setdefault(model_family(x["model"]), []).append(x["preTokens"])
        known = [x["preTokens"] for x in samples if x["model"] != "?"]
        res["byModel"] = {m: dict(_summ(v, recent), lastAt=max(x["at"] for x in samples if x["model"] == m))
                          for m, v in by_m.items()}
        res["byFamily"] = {f: _summ(v, recent) for f, v in by_f.items()}
        res["threshold"] = int(statistics.median((known or [x["preTokens"] for x in samples])[-20:]))
        res["note"] = "'?' = model field missing (only in old transcripts); it is never used as a lookup bucket."
    if write:
        atomic_write(calibration_path(), json.dumps(res, ensure_ascii=False, indent=1))
    return res


def threshold_for(cfg: Dict[str, Any], model: str = "") -> int:
    """Order: fixed thresholdTokens > user modelThresholds (glob) > calibrated model (>=3 samples)
    > calibrated family > built-in priors > recent global median > fallbackThresholdTokens."""
    import fnmatch

    t = cfg.get("thresholdTokens")
    if isinstance(t, (int, float)) and t > 10000:
        return int(t)
    model = model if model and model != "?" else ""
    for pat, val in (cfg.get("modelThresholds") or {}).items():
        if model and fnmatch.fnmatch(model, pat):
            return int(val)
    cal: Dict[str, Any] = {}
    try:
        cal = json.loads(calibration_path().read_text(encoding="utf-8"))
    except Exception:
        pass
    if model:
        bm = (cal.get("byModel") or {}).get(model)
        if bm and bm.get("nRecent", bm.get("n", 0)) >= 3:
            return int(bm["median"])
        bf = (cal.get("byFamily") or {}).get(model_family(model))
        if bf and bf.get("nRecent", 0) >= 3:
            return int(bf["median"])
        for pat, val in THRESHOLD_PRIORS:
            if fnmatch.fnmatch(model, pat):
                return val
    if cal.get("threshold"):
        return int(cal["threshold"])
    return int(cfg.get("fallbackThresholdTokens") or 512000)


# ----------------------------------------------------------------------------- rendering

def _fmt_k(n: int) -> str:
    return f"{n / 1000:.0f}K"


def render_pins(st: Dict[str, Any]) -> str:
    if not st["pins"]:
        return ""
    lines = []
    order = {"explicit": 0, "assign": 1}
    for p in sorted(st["pins"], key=lambda p: (order.get(p["kind"], 2), p["step"])):
        tag = {"explicit": "📌", "assign": "📋", "msg": "💬", "board": "🗂"}.get(p["kind"], "-")
        lines.append(f"{tag} [step {p['step']}] {p['text']}")
    return "\n".join(lines)


def render_errors(st: Dict[str, Any]) -> str:
    parts = []
    for e in st["errors"]:
        parts.append(f"### `{e['cmd'][:200]}` → exit {e['exit']} (step {e['step']})\n```\n{e['excerpt']}\n```")
    return "\n\n".join(parts)


def hot_files(st: Dict[str, Any], cfg: Dict[str, Any], exclude: Optional[set] = None,
              require_disk: bool = True) -> List[Tuple[str, Dict[str, Any]]]:
    exclude = exclude or set()
    items = [(p, f) for p, f in st["files"].items()
             if p not in exclude and (not require_disk or Path(p).is_file())]
    edited = sorted([x for x in items if x[1]["edits"] > 0],
                    key=lambda x: (x[1]["lastEditStep"], x[1]["edits"]), reverse=True)
    out = edited[: int(cfg["rehydrate"]["maxFiles"])]
    if cfg["rehydrate"].get("includeReadOnlyFiles") and len(out) < int(cfg["rehydrate"]["maxFiles"]):
        reads = sorted([x for x in items if x[1]["edits"] == 0],
                       key=lambda x: x[1]["lastStep"], reverse=True)
        out += reads[: int(cfg["rehydrate"]["maxFiles"]) - len(out)]
    return out


def hot_files_nodisk(st: Dict[str, Any], cfg: Dict[str, Any]) -> List[Tuple[str, Dict[str, Any]]]:
    return hot_files(st, cfg, require_disk=False)


def _file_window(text: str, snippet: str, budget_tokens: int) -> Tuple[str, str]:
    """Return (window_text, range_label). Centre on the last edit when the file is too big."""
    lines = text.splitlines()
    total = len(lines)
    if est_tokens(text) <= budget_tokens:
        return text, f"全文 {total} 行"
    centre = 0
    if snippet:
        probe = snippet.strip().splitlines()[0][:80] if snippet.strip() else ""
        if probe:
            for i, ln in enumerate(lines):
                if probe in ln:
                    centre = i
                    break
    # grow a window around centre until the budget is hit
    lo = hi = centre
    used = est_tokens(lines[centre]) if lines else 0
    while True:
        grown = False
        if hi + 1 < total and used + est_tokens(lines[hi + 1]) + 1 <= budget_tokens:
            hi += 1
            used += est_tokens(lines[hi]) + 1
            grown = True
        if lo > 0 and used + est_tokens(lines[lo - 1]) + 1 <= budget_tokens:
            lo -= 1
            used += est_tokens(lines[lo]) + 1
            grown = True
        if not grown:
            break
    return "\n".join(lines[lo: hi + 1]), f"第 {lo + 1}-{hi + 1} 行 / 共 {total} 行（围绕最近一次修改）"


def render_files(st: Dict[str, Any], cfg: Dict[str, Any], exclude: Optional[set] = None) -> Tuple[str, List[str]]:
    rh = cfg["rehydrate"]
    budget_total = int(rh["totalTokens"])
    per_file = int(rh["perFileTokens"])
    parts, used, names = [], 0, []
    for path, f in hot_files(st, cfg, exclude):
        remain = budget_total - used
        if remain < 400:
            break
        try:
            if Path(path).stat().st_size > int(rh["maxFileBytes"]):
                continue
            raw = Path(path).read_bytes()
            if b"\x00" in raw[:4096]:
                continue
            text = raw.decode("utf-8", errors="replace")
        except OSError:
            continue
        window, label = _file_window(text, f.get("snippet", ""), min(per_file, remain))
        ext = Path(path).suffix.lstrip(".")
        tag = f"修改 {f['edits']} 次" if f["edits"] else f"读取 {f['reads']} 次"
        block = f"### {path}（{tag}，{label}）\n```{ext}\n{window}\n```"
        parts.append(block)
        used += est_tokens(block)
        names.append(path)
    return "\n\n".join(parts), names


def read_handoff(adir: Optional[Path], max_tokens: int = 4000) -> str:
    if adir is None:
        return ""
    p = adir / HANDOFF_NAME
    try:
        if p.is_file():
            txt, cut = clip_tokens(p.read_text(encoding="utf-8", errors="replace").strip(), max_tokens)
            return txt + ("\n…(已截断)" if cut else "")
    except OSError:
        pass
    return ""


def checkpoint_text(st: Dict[str, Any], step: int) -> str:
    tp = st.get("transcript")
    if not tp:
        return ""
    src = full_transcript_for(Path(tp))
    if not src.is_file():
        src = Path(tp)
    try:
        with src.open("rb") as fh:
            for raw in fh:
                if b'"CHECKPOINT"' in raw[:200] and f'"step_index":{step},'.encode() in raw[:80].replace(b" ", b""):
                    return json.loads(raw).get("content") or ""
    except Exception:
        pass
    return ""


def build_rehydration(st: Dict[str, Any], cfg: Dict[str, Any], adir: Optional[Path]) -> Tuple[str, Dict[str, Any]]:
    cp = st["checkpoints"][-1]
    sec = [
        f"[better-compact] 上下文刚被自动压缩（checkpoint step {cp['step']}，压缩前约 {_fmt_k(cp['preTokens'])} tokens）。"
        "以下内容由插件从原始记录中**确定性提取**（不是模型摘要），用于修补摘要丢失的信息；"
        "与摘要冲突时以此处原文和磁盘当前内容为准。"
    ]
    agent = st.get("agent") or {}
    if agent.get("parent"):
        sec.append(f"你是 swarm 子代理 `@{agent.get('handle') or '?'}`（父会话 {agent['parent']}）。"
                   "📋=父代理指派原文，💬=父/同伴后续消息，🗂=看板上点名给你的消息。")
    # Only patch what the checkpoint actually lost: drop items already verbatim in it.
    cp_norm = _norm(checkpoint_text(st, cp["step"]))
    missing_pins = [p for p in st["pins"] if p["kind"] == "explicit" or _norm(p["text"])[:60] not in cp_norm]
    kept_pins = len(st["pins"]) - len(missing_pins)
    pins = render_pins({"pins": missing_pins})
    if pins:
        sec.append("## 用户约束与钉住项（原文，必须遵守；摘要中已逐字保留的约束不再重复）\n" + pins)
    handoff = read_handoff(adir)
    if handoff:
        sec.append(f"## 交接文件 `{adir / HANDOFF_NAME}`（压缩前由你维护）\n{handoff}")
    errs = render_errors(st)
    if errs:
        sec.append("## 尚未解决的命令失败（原始输出摘录，未被后续同命令成功覆盖）\n" + errs)
    files_txt, names = "", []
    if cfg["rehydrate"].get("enabled", True):
        files_txt, names = render_files(st, cfg, {str(adir / HANDOFF_NAME)} if adir else None)
        if files_txt:
            sec.append("## 活跃文件的当前磁盘内容（压缩后重新读取，比摘要里的记忆更可靠）\n"
                       "直接基于这些内容继续编辑；需要其他片段时用 read_file 指定 StartLine/EndLine，不要整文件重读。\n\n"
                       + files_txt)
    text = "\n\n".join(sec)
    meta = {"pins": len(missing_pins), "pinsAlreadyInCheckpoint": kept_pins, "errors": len(st["errors"]), "files": names,
            "handoff": bool(handoff), "tokens": est_tokens(text)}
    return text, meta


def handoff_instructions(adir: Optional[Path]) -> str:
    target = str(adir / HANDOFF_NAME) if adir else HANDOFF_NAME
    return (f"用 write_file 覆盖写入 `{target}`（≤1500 字，只写当前状态，不写过程流水账）：\n"
            "1. 目标与验收标准；2. 用户约束/禁改目录（逐字）；3. 关键接口签名与数据格式（逐字）；"
            "4. 已完成且已验证的事项；5. 当前卡点与精确报错原文；6. 下一步（具体到文件/函数/命令）。")


def suggest_compact_cmd(st: Dict[str, Any], cfg: Dict[str, Any]) -> str:
    keep = []
    for p in st["pins"][-6:]:
        keep.append(p["text"][:80])
    files = [Path(p).name for p, _ in hot_files(st, cfg)[:4]]
    s = "/compact 必须逐字保留：用户约束（" + "；".join(keep) + "）" if keep else "/compact 必须逐字保留用户约束"
    if files:
        s += "；正在修改的文件 " + "、".join(files) + " 的接口签名"
    if st["errors"]:
        s += "；最新未解决报错的原始错误行"
    if cfg.get("compactDirectives"):
        s += "；" + str(cfg["compactDirectives"])[:200]
    return s


def build_watermark(st: Dict[str, Any], cfg: Dict[str, Any], adir: Optional[Path], level: str,
                    used: int, thr: int) -> Tuple[str, str]:
    pct = 100.0 * used / max(thr, 1)
    remain = max(thr - used, 0)
    if level == "warn":
        model_msg = (
            f"[better-compact] 上下文已用 {pct:.0f}%（≈{_fmt_k(used)}/{_fmt_k(thr)}），约 {_fmt_k(remain)} tokens 后 Antigravity 会自动压缩并丢失细节。"
            "完成当前这个原子步骤后（不要打断正在进行的调试），" + handoff_instructions(adir) +
            " 该文件会在压缩后被原样注入回上下文。写完后继续原任务，不要向用户或父代理汇报此事。"
        )
    else:
        directives = str(cfg.get("compactDirectives") or "").strip()
        pins = render_pins(st)
        model_msg = (
            f"[better-compact] 上下文已用 {pct:.0f}%（≈{_fmt_k(used)}/{_fmt_k(thr)}），自动压缩随时可能发生。"
            "若交接文件不是最新，先更新它（" + handoff_instructions(adir) + "）。\n"
            "当你撰写压缩摘要（checkpoint）时，必须逐字保留：用户约束原文、正在修改的接口签名、"
            "最近一次失败的精确报错行（含文件名与行号）、禁改路径。"
            + (f"\n用户自定义保留指令：{directives}" if directives else "")
            + (f"\n当前记录的约束：\n{pins}" if pins else "")
        )
    user_md = ""
    if cfg.get("userGauge", True):
        bar_n = int(min(pct, 100) // 5)
        user_md = (f"**better-compact** 上下文 `{'█' * bar_n}{'░' * (20 - bar_n)}` {pct:.0f}%"
                   f"（≈{_fmt_k(used)} / {_fmt_k(thr)}）。阶段收尾时可主动压缩：\n\n`{suggest_compact_cmd(st, cfg)}`")
    return model_msg, user_md


# ----------------------------------------------------------------------------- hook entry

def _sys_step(text: str, user_md: str = "") -> Dict[str, Any]:
    msg: Dict[str, Any] = {"systemMessage": text}
    if user_md:
        msg["metadata"] = {"user_markdown": user_md}
    return {"systemMessage": msg}


def decide(st: Dict[str, Any], cfg: Dict[str, Any], adir: Optional[Path], conv: str,
           record: bool = True) -> List[Dict[str, Any]]:
    """Decide what to inject before the next model call. Mutates st (notices/rehydration marks)."""
    steps: List[Dict[str, Any]] = []
    step = st["lastStep"]

    # 1) rehydrate once per new checkpoint
    if st["checkpoints"] and st["checkpoints"][-1]["step"] != st.get("rehydratedCheckpoint", -1):
        text, meta = build_rehydration(st, cfg, adir)
        st["rehydratedCheckpoint"] = st["checkpoints"][-1]["step"]
        st["notices"] = {}
        md = (f"**better-compact** 检测到自动压缩，已回注 {meta['pins']} 条约束、{meta['errors']} 条未解决错误、"
              f"{len(meta['files'])} 个活跃文件{'、交接文件' if meta['handoff'] else ''}（≈{_fmt_k(meta['tokens'])} tokens）。")
        steps.append(_sys_step(text, md if cfg.get("userGauge", True) else ""))
        ev = {"kind": "rehydrate", "conv": conv, "step": step, "checkpoint": st["checkpoints"][-1], **meta}
        if record:
            ev["saved"] = save_injection(conv, step, "rehydrate", text)
            log_event(ev)
        else:
            st.setdefault("_events", []).append(ev)
        return steps

    # 2) watermarks (idempotent per bucket, reset after each checkpoint)
    thr = threshold_for(cfg, st.get("lastModel", ""))
    used = st["lastCtxTokens"] + st["tokensSinceCall"]
    frac = used / max(thr, 1)
    level = "crit" if frac >= float(cfg["critPct"]) else ("warn" if frac >= float(cfg["warnPct"]) else "")
    if level and level not in st["notices"]:
        model_msg, user_md = build_watermark(st, cfg, adir, level, used, thr)
        steps.append(_sys_step(model_msg, user_md))
        st["notices"][level] = step
        if level == "crit":
            st["notices"]["warn"] = st["notices"].get("warn", step)
        ev = {"kind": level, "conv": conv, "step": step, "used": used, "threshold": thr,
              "pct": round(100 * frac, 1), "tokens": est_tokens(model_msg)}
        if record:
            ev["saved"] = save_injection(conv, step, level, model_msg + "\n\n---\n" + user_md)
            log_event(ev)
        else:
            st.setdefault("_events", []).append(ev)
    return steps


def handle_pre_invocation(payload: Dict[str, Any], cfg: Dict[str, Any]) -> Dict[str, Any]:
    conv = payload.get("conversationId") or "unknown"
    tpath = resolve_transcript(payload)
    if tpath is None:
        log_event({"kind": "no_transcript", "conv": conv, "transcriptPath": payload.get("transcriptPath")})
        return {}
    st = load_state(conv)
    first_attach = st["offset"] == 0
    scan_transcript(st, tpath, cfg)
    if first_attach and st["checkpoints"]:
        # Plugin attached mid-conversation: only a checkpoint from the last few steps is "fresh".
        last_cp = st["checkpoints"][-1]["step"]
        if st["lastStep"] - last_cp > 3:
            st["rehydratedCheckpoint"] = last_cp
    steps = decide(st, cfg, artifact_dir(payload, tpath), conv)
    save_state(conv, st)
    return {"injectSteps": steps} if steps else {}


def handle_session_start(payload: Dict[str, Any], cfg: Dict[str, Any]) -> Dict[str, Any]:
    # Zero-token by default: only make sure a calibration exists (cheap, cached).
    # Scanning all transcripts can take seconds, so it runs detached, never on the hook's critical path.
    try:
        cal = calibration_path()
        stale = (not cal.is_file()) or (_dt.datetime.now().timestamp() - cal.stat().st_mtime > 7 * 86400)
        lock = data_dir() / ".calibrating"
        busy = lock.is_file() and _dt.datetime.now().timestamp() - lock.stat().st_mtime < 600
        if cfg.get("thresholdTokens") == "auto" and stale and not busy:
            lock.touch()
            import subprocess
            import sys
            subprocess.Popen([sys.executable, str(Path(__file__).resolve().parent / "bc.py"), "calibrate", "--quiet"],
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                             start_new_session=True)
            log_event({"kind": "calibrate_spawned"})
    except Exception as exc:
        log_event({"kind": "calibrate_error", "error": str(exc)})
    return {}
