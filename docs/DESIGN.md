# better-compact 设计记录

日期：2026-12-11　目标宿主：Google Antigravity 2.39.0（macOS 桌面版）

## 1. 事实基础（作者本机实测）

- Antigravity `language_server` 内嵌 hooks 文档：事件只有 `SessionStart / PreToolUse / PostToolUse / PreInvocation / PostInvocation / Stop`，**没有 PreCompact/PostCompact**，hooks 也**无法触发压缩**（社区 issue #1317 / #2458 / #1442 一致）。
- 压缩阈值在内部 `CompactionConfig.token_threshold`（服务端/内部配置），用户侧不开放；不改二进制（会破坏签名）。
- 作者本机 40 个最大会话、124 次压缩：Gemini 4 系列压缩前上下文约 483K–513K tokens，压缩后约 12K（8 段摘要约 10K tokens）。
- 上下文构成：工具输出约占 65%（read_file 49.5%、run_command 22.7%、read_board 16.1%）；Antigravity 已对超长输出做"中间截断 + 落盘 output.txt"，同范围重复读仅占 read_file 的 0.8%。
  ⇒ 继续压缩单条工具输出收益有限（且 `live-compact` 已做得很好）；**真正的损失在"压缩时丢了什么"**：早期约束原文、精确报错、活跃源码、交接状态。

## 2. 机制映射（借鉴 → Antigravity 可用扩展点）

| 借鉴来源 | 机制 | 本插件实现 |
|---|---|---|
| Claude Code PreCompact hook | 压缩前落盘状态 | PreInvocation 水位监测（默认 70%）→ 注入一次性提示，让模型更新 `better_compact_handoff.md` |
| Codex `compact_prompt` | 用户自定义压缩保留指令 | 临界水位（默认 88%）注入"压缩保留指令"（用户可在 config 中写 `compactDirectives`）+ 约束原文 |
| Codex `model_auto_compact_token_limit` | 用户控制阈值 | 阈值从本机历史压缩点按模型/家族自动标定（`bc.py calibrate`，只用最近样本），支持 `modelThresholds` 覆盖，水位百分比可配；用户可见水位提示 + 生成好的 `/compact` 指令 |
| Claude Code 压缩后重读文件（≤5 文件 / 5K / 50K） | rehydration | 检测到新 CHECKPOINT → 注入：约束原文、交接文件、未解决错误原文、最近修改文件的**当前磁盘内容**（默认 5 文件 / 6K / 30K tokens） |
| Claude Code 摘要"All User Messages 逐字保留" | 约束不丢 | 确定性抽取用户消息中的约束句（不要/禁止/必须/never/must…）与显式 `PIN:`/`📌`/`钉住：` 行，逐字保存 |
| context-mode / agy-autoresearch | 通过 transcript 检测压缩 | 增量解析 transcript.jsonl（字节偏移），以 `type=CHECKPOINT` + token 骤降双信号检测 |

## 3. 不做的事（及原因）

- 不改 Antigravity 二进制/asar：破坏签名、升级即失效。
- 不重复实现在线工具输出压缩：推荐搭配 `fxxk-five/antigravity-live-compact`（MIT）。
- 不调用额外模型：全部确定性处理，零额外模型开销。

## 4. 实测中发现并修正的假设

- **钩子拿到的是 `transcript_full.jsonl`**，不是 `transcript.jsonl`（后者会截断长字段）。评估也改为读取 full 版。
- **swarm 子代理不运行插件里的 hooks**（实测：9 次子代理模型调用，插件钩子 0 次调用）。二进制中的 `runsAgentPluginsHooks` / `specInheritsUserHooks` 表明子代理只继承用户级 hooks，所以提供了 `user_hooks.py`，把同一个脚本注册到 `~/.gemini/config/hooks.json`。注册后实测：已经存在的子代理也会立即生效，主会话的重复调用会被去重。
- **压缩阈值曾经变过**：2026-11 中旬以前所有模型都被客户端上限压在 256K（antigravity-cli#1432），之后服务端把 Gemini 4 上调到约 512K（#1586）。因此标定时每个模型/家族只用最近 10 个样本。
- **子代理的约束来源不同**：任务和约束来自父代理消息与看板，而不是 USER_INPUT。

## 5. 留痕

- `PLUGIN_DATA/events.jsonl`：每次注入/检测/错误的结构化记录。
- `PLUGIN_DATA/injections/<conv>/<step>-<kind>.md`：注入的完整原文。
- `PLUGIN_DATA/state/<conv>.json`：每会话状态。
- `research/`：基线测量与回放评估结果。
