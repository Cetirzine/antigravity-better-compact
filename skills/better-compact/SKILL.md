---
name: better-compact
description: Inspect or configure the Better Compact context-compaction plugin (context watermark, calibrated compaction threshold, pinned constraints, open errors, files to re-inject after compaction, handoff file, warn/crit thresholds, custom compaction directives). Activate when the user asks about context usage, compaction, /compact suggestions, pins, or Better Compact settings.
---

# Better Compact: status and configuration

Plugin root: `~/.gemini/config/plugins/better-compact/`
Data dir (state, logs, saved injections): `~/.gemini/antigravity/plugin_data/better-compact/`

## Show status for the current conversation

```bash
python3 ~/.gemini/config/plugins/better-compact/scripts/bc.py status <conversationId>
```

Leave out the id to use the most recently active conversation. The output shows context usage against the calibrated threshold, the recorded constraints, open errors, the files that would be re-injected after compaction, and a ready-to-paste `/compact` instruction. Pass this output to the user exactly as printed.

## Change settings

Write overrides to `~/.gemini/antigravity/plugin_data/better-compact/config.json`. That file survives plugin updates and is deep-merged over the plugin's `config.json`. Write only the keys the user asked to change. Common keys:

| key | meaning | default |
|---|---|---|
| `warnPct` | ask the model to refresh the handoff file at this fraction of the threshold | 0.70 |
| `critPct` | inject compaction directives at this fraction | 0.88 |
| `thresholdTokens` | `"auto"` (per-model, learned from local history) or an integer | `"auto"` |
| `compactDirectives` | extra "always keep" text for the compaction summary (Codex `compact_prompt` analogue) | `""` |
| `rehydrate.maxFiles` / `perFileTokens` / `totalTokens` | post-compaction file re-injection budget | 5 / 6000 / 30000 |
| `userGauge` | show the user a context gauge and a suggested `/compact` line | true |
| `enabled` | master switch | true |

The new values apply from the next model call. No restart is needed.

## Recalibrate the threshold

```bash
python3 ~/.gemini/config/plugins/better-compact/scripts/bc.py calibrate
```

## Pins

The user can type `PIN: <text>`, `📌 <text>` or `钉住：<text>` in chat. That line is kept for the rest of the session and re-injected verbatim after every compaction.
