#!/usr/bin/env python3
"""better-compact CLI.

  bc.py calibrate [--quiet]            learn the auto-compaction threshold from local history
  bc.py status [CONV_ID]               show state of a conversation (default: most recent)
  bc.py replay CONV_ID|TRANSCRIPT      replay a past transcript through the hook logic
  bc.py eval [--top N] [--out DIR]     replay the N largest transcripts, report retention stats
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from typing import Any, Dict, List

sys.path.insert(0, str(Path(__file__).resolve().parent))
import bc_core as core  # noqa: E402


def _brain() -> Path:
    return core.antigravity_home() / "brain"


def _transcript_for(arg: str) -> Path:
    p = Path(arg)
    if p.is_file():
        return p
    logs = _brain() / arg / ".system_generated" / "logs"
    full = logs / "transcript_full.jsonl"
    return full if full.is_file() else logs / "transcript.jsonl"


def cmd_calibrate(a: argparse.Namespace) -> int:
    try:
        res = core.calibrate()
    finally:
        (core.data_dir() / ".calibrating").unlink(missing_ok=True) if sys.version_info >= (3, 8) else None
    core.log_event({"kind": "calibrate", "samples": res.get("samples"), "threshold": res.get("threshold")})
    if not a.quiet:
        print(json.dumps(res, ensure_ascii=False, indent=1))
    return 0


def cmd_status(a: argparse.Namespace) -> int:
    cfg = core.load_config()
    conv = a.conv
    if not conv:
        states = sorted((core.data_dir() / "state").glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True)
        if not states:
            print("还没有任何会话状态（插件尚未在 Antigravity 中运行过）。")
            return 1
        conv = states[0].stem
    st = core.load_state(conv)
    # scan the same file the hook scans (Antigravity passes transcript_full.jsonl)
    tp = Path(st["transcript"]) if st.get("transcript") else _transcript_for(conv)
    if not tp.is_file():
        tp = _transcript_for(conv)
    if tp.is_file():
        core.scan_transcript(st, tp, cfg)
    thr = core.threshold_for(cfg, st.get("lastModel", ""))
    used = st["lastCtxTokens"] + st["tokensSinceCall"]
    print(f"会话 {conv}  模型 {st.get('lastModel') or '?'}")
    print(f"上下文 ≈{used:,} / 阈值 {thr:,} tokens（{100 * used / thr:.1f}%），已压缩 {len(st['checkpoints'])} 次")
    print(f"水位提醒已发：{st['notices'] or '无'}")
    print(f"\n约束/钉住 {len(st['pins'])} 条：\n{core.render_pins(st) or '  (无)'}")
    print(f"\n未解决错误 {len(st['errors'])} 条：")
    for e in st["errors"]:
        print(f"  step {e['step']} exit {e['exit']}: {e['cmd'][:100]}")
    print("\n压缩后将回注的活跃文件：")
    for p, f in core.hot_files(st, cfg):
        print(f"  {p}  (edits {f['edits']}, reads {f['reads']}, last step {f['lastStep']})")
    adir = core.artifact_dir({}, tp if tp.is_file() else None)
    print(f"\n交接文件：{adir / core.HANDOFF_NAME if adir else '?'}  存在={bool(adir and (adir / core.HANDOFF_NAME).is_file())}")
    print(f"\n建议的手动压缩指令：\n{core.suggest_compact_cmd(st, cfg)}")
    return 0


# ----------------------------------------------------------------------------- replay / eval

def _grams(s: str, n: int = 4) -> set:
    s = re.sub(r"\s+", " ", s.lower()).strip()
    return {s[i:i + n] for i in range(len(s) - n + 1)}


def _present(needle: str, hay_norm: str, hay_grams: set) -> Dict[str, bool]:
    """exact: normalized needle (first 60 chars) is a substring of the summary.
    fuzzy: >=70% of the needle's char 4-grams occur in the summary (paraphrase-tolerant)."""
    n = core._norm(needle)
    exact = bool(n) and n[:60] in hay_norm
    g = _grams(needle)
    fuzzy = exact or (len(g) >= 8 and len(g & hay_grams) / len(g) >= 0.7)
    return {"exact": exact, "fuzzy": fuzzy}


def _checkpoint_texts(tp: Path) -> Dict[int, str]:
    out: Dict[int, str] = {}
    full = core.full_transcript_for(tp)
    src = full if full.is_file() else tp
    with src.open("rb") as fh:
        for raw in fh:
            if b'"CHECKPOINT"' in raw[:200]:
                try:
                    r = json.loads(raw)
                    out[int(r["step_index"])] = r.get("content") or ""
                except Exception:
                    pass
    return out


def replay(tp: Path, cfg: Dict[str, Any]) -> Dict[str, Any]:
    st = core.new_state()
    st["transcript"] = str(tp)
    cps = _checkpoint_texts(tp)
    conv = tp.parts[-4] if len(tp.parts) >= 4 else tp.stem
    cp_reports: List[Dict[str, Any]] = []
    with tp.open("rb") as fh:
        for raw in fh:
            try:
                r = json.loads(raw)
            except Exception:
                continue
            t = r.get("type")
            if t == "PLANNER_RESPONSE":  # PreInvocation fires right before this model call
                core.decide(st, cfg, None, conv, record=False)
            if t == "CHECKPOINT":
                summary = cps.get(int(r.get("step_index", -1)), r.get("content") or "")
                body = summary  # whole checkpoint: "# User Requests" preamble + <summary>
                hn, hb = core._norm(body), _grams(body)
                pins = [_present(p["text"], hn, hb) for p in st["pins"]]
                errs = []
                for e in st["errors"]:
                    sig = [ln for ln in e["excerpt"].splitlines() if core._ERRLINE_RE.search(ln)]
                    errs.append(_present((sig[-1] if sig else e["excerpt"][-120:]).strip(), hn, hb))
                files = [(p in body) or (Path(p).name in body) for p, _ in core.hot_files_nodisk(st, cfg)]
                cp_reports.append({
                    "step": r.get("step_index"), "preTokens": st["lastCtxTokens"],
                    "summaryTokens": core.est_tokens(body),
                    "pins": len(pins), "pinsExact": sum(x["exact"] for x in pins),
                    "pinsFuzzy": sum(x["fuzzy"] for x in pins),
                    "openErrors": len(errs), "errorsExact": sum(x["exact"] for x in errs),
                    "errorsFuzzy": sum(x["fuzzy"] for x in errs),
                    "hotFiles": len(files), "hotFilesMentioned": sum(files),
                })
            core.process_row(st, r, cfg, tp)
    evs = st.get("_events", [])
    return {
        "conv": conv, "transcript": str(tp), "checkpoints": cp_reports,
        "kind": "subagent" if (st.get("agent") or {}).get("parent") else "main",
        "agent": st.get("agent") or {}, "pinKinds": {k: sum(p["kind"] == k for p in st["pins"])
                                                     for k in ("auto", "explicit", "assign", "msg", "board")},
        "events": [{k: v for k, v in e.items() if k in ("kind", "step", "pct", "tokens", "pins", "errors")}
                   for e in evs],
        "injectTokens": {k: sum(e.get("tokens", 0) for e in evs if e["kind"] == k) for k in ("warn", "crit", "rehydrate")},
    }


def cmd_replay(a: argparse.Namespace) -> int:
    cfg = core.load_config()
    cfg["rehydrate"]["enabled"] = not a.no_files
    res = replay(_transcript_for(a.target), cfg)
    print(json.dumps(res, ensure_ascii=False, indent=1))
    return 0


def cmd_eval(a: argparse.Namespace) -> int:
    cfg = core.load_config()
    cfg["rehydrate"]["enabled"] = False  # historical file contents are gone; measure the rest
    # hooks receive transcript_full.jsonl (verified live), so replay that file when it exists
    tps = sorted(_brain().glob("*/.system_generated/logs/transcript_full.jsonl"), key=lambda p: p.stat().st_size, reverse=True)
    tps = [p for p in tps if b'"CHECKPOINT"' in p.read_bytes()][: a.top]
    results = [replay(p, cfg) for p in tps]
    agg = _aggregate(results)
    agg["byKind"] = {k: _aggregate([r for r in results if r["kind"] == k]) for k in ("main", "subagent")}
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    (out / "eval_detail.json").write_text(json.dumps(results, ensure_ascii=False, indent=1), encoding="utf-8")
    (out / "eval_summary.json").write_text(json.dumps(agg, ensure_ascii=False, indent=1), encoding="utf-8")
    print(json.dumps(agg, ensure_ascii=False, indent=1))
    return 0


def _aggregate(results: List[Dict[str, Any]]) -> Dict[str, Any]:
    cps = [c for r in results for c in r["checkpoints"]]
    agg: Dict[str, Any] = {"transcripts": len(results), "checkpoints": len(cps)}
    for k in ("pins", "pinsExact", "pinsFuzzy", "openErrors", "errorsExact", "errorsFuzzy", "hotFiles", "hotFilesMentioned"):
        agg[k] = sum(c[k] for c in cps)

    def rate(n: str, d: str) -> str:
        return f"{100 * agg[n] / agg[d]:.1f}%" if agg[d] else "n/a"

    agg["rates"] = {
        "constraintsVerbatimInCheckpoint": rate("pinsExact", "pins"),
        "constraintsRoughlyInCheckpoint": rate("pinsFuzzy", "pins"),
        "openErrorLineVerbatimInCheckpoint": rate("errorsExact", "openErrors"),
        "openErrorLineRoughlyInCheckpoint": rate("errorsFuzzy", "openErrors"),
        "hotFilesNamedInCheckpoint": rate("hotFilesMentioned", "hotFiles"),
    }
    n_ev = [e for r in results for e in r["events"]]
    agg["injections"] = {k: sum(1 for e in n_ev if e["kind"] == k) for k in ("warn", "crit", "rehydrate")}
    agg["avgInjectTokens"] = {
        k: int(sum(r["injectTokens"][k] for r in results) / max(1, agg["injections"][k])) for k in ("warn", "crit", "rehydrate")
    }
    agg["pinKinds"] = {k: sum(r["pinKinds"][k] for r in results) for k in ("auto", "explicit", "assign", "msg", "board")}
    agg["withAgentHandle"] = sum(1 for r in results if (r.get("agent") or {}).get("handle"))
    return agg


def main() -> int:
    ap = argparse.ArgumentParser(prog="bc.py")
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("calibrate"); s.add_argument("--quiet", action="store_true"); s.set_defaults(fn=cmd_calibrate)
    s = sub.add_parser("status"); s.add_argument("conv", nargs="?"); s.set_defaults(fn=cmd_status)
    s = sub.add_parser("replay"); s.add_argument("target"); s.add_argument("--no-files", action="store_true")
    s.set_defaults(fn=cmd_replay)
    s = sub.add_parser("eval"); s.add_argument("--top", type=int, default=30)
    s.add_argument("--out", default="research/eval"); s.set_defaults(fn=cmd_eval)
    a = ap.parse_args()
    return a.fn(a)


if __name__ == "__main__":
    sys.exit(main())
