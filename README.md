# Better Compact：给 Antigravity 补上 PreCompact / PostCompact

Antigravity 的自动压缩不给用户阈值开关，不能自定义压缩提示词，也没有 PreCompact/PostCompact 钩子；压缩后也不会把活跃源码重新读回上下文。本插件只用官方 `hooks.json` 扩展点（`SessionStart` + `PreInvocation`）把这几块补上：

| 能力 | 借鉴自 | 本插件做法 |
|---|---|---|
| 压缩前落盘 | Claude Code `PreCompact` | 上下文达到阈值的 70% 时，提示模型在当前原子步骤完成后，把交接单写到 `better_compact_handoff.md` |
| 自定义压缩保留指令 | Codex `compact_prompt` | 达到 88% 时注入"压缩保留指令"：用户约束原文、接口签名、精确报错、禁改路径，外加你在 `compactDirectives` 里写的内容 |
| 阈值可控 | Codex `model_auto_compact_token_limit` | 按模型从本机历史压缩点**自动标定**阈值（实测 Gemini 4 Pro 档约 510K，Flash 约 256K）；所有百分比都可配置；给用户显示水位条和一行可直接粘贴的 `/compact …` 指令 |
| 压缩后重读源码 | Claude Code 压缩后 re-read（≤5 文件 / 5K / 50K） | 检测到新的 CHECKPOINT 后回注：约束原文（只补摘要里缺的）、交接单、未解决报错的原始输出、最近修改文件的**当前磁盘内容**（默认 5 个文件，单文件 6K、合计 30K tokens；大文件取最近一次修改附近的窗口） |
| 约束不丢 | Claude Code 摘要中"逐字保留用户消息" | 从用户消息里确定性抽取约束句（不要/禁止/必须/never/must…）；以 `PIN:`、`📌`、`钉住：` 开头的行强制钉住 |

**兼容 swarm 子代理**（作者本机的 340 个会话中有 288 个是子代理）：子代理没有用户消息，插件会从父代理的指派消息（📋）、后续消息（💬）和看板上点名给本代理的消息（🗂，群发消息只取提到本代理的行）中抽取约束；识别角色名 `@handle`；跳过后台任务完成通知和看板/配额通知；跟随协调者的"切换模型"消息改用对应阈值；协调者会话里子代理发来的回报不当作约束。注意：子代理需要额外注册用户级 hook，见下文“swarm 子代理”一节。

全程不额外调用模型，也不依赖第三方包（Python ≥3.9 标准库）。任何异常都 fail-open，不会卡住 Agent。

## 实测数据（作者本机历史会话回放，`bc.py eval --top 200`，与钩子同样读取 `transcript_full.jsonl`）

| 指标 | 主会话（12 个，37 次压缩） | swarm 子代理（71 个，137 次压缩） |
|---|---|---|
| 约束句在 checkpoint 中逐字保留 | 21.1% | 44.1%（父代理指派大多会保留在 "Parent Agent Messages" 中） |
| 最近未解决报错的错误行逐字保留 | 1.4% | 11.7% |
| 活跃文件被提到文件名（只有名字） | 84.3% | 84.4% |
| 单次注入平均成本：预警 / 临界 / 回注（不含文件内容） | 157 / 625 / 863 tokens | 157 / 634 / 984 tokens |

压缩阈值由模型决定，与是否子代理无关（见下文“各模型的压缩阈值”）。Hook 耗时：首次全量扫描 6.4MB 的 transcript 约 0.21s，增量扫描约 0.04s。判定口径：逐字 = 规范化后前 60 个字符是 checkpoint 的子串；模糊 = 70% 以上的字符 4-gram 命中。方法和完整汇总见 [docs/EVALUATION.md](docs/EVALUATION.md)，在你自己的机器上可以用 `bc.py eval` 复现。

## 安装

需要 Antigravity 2.x 桌面版，以及 PATH 中可用的 `python3`（≥3.9，只用标准库）。

```bash
git clone https://github.com/Cetirzine/antigravity-better-compact.git ~/.gemini/config/plugins/better-compact
python3 ~/.gemini/config/plugins/better-compact/scripts/bc.py calibrate              # 用本机历史压缩点标定阈值
python3 ~/.gemini/config/plugins/better-compact/scripts/user_hooks.py install        # 让 swarm 子代理也生效（见下文）
```

插件放进该目录后，Antigravity 会自动发现，新开一个对话即生效。更新：在插件目录里执行 `git pull`。运行测试：`python3 -m unittest discover -s tests`。

## swarm 子代理：需要额外注册用户级 hook（重要）

实测（Antigravity 2.39.0）：swarm worker **不运行插件里的 hooks**。探针期间 3 个子代理共发生 9 次模型调用，插件钩子被调用 0 次；同期主会话调用了 10 次。二进制中的 `runsAgentPluginsHooks` 和 `specInheritsUserHooks` 表明子代理只继承**用户级** hooks（`~/.gemini/config/hooks.json`）。所以要覆盖子代理，必须在用户级 hooks 里也注册一次：

```bash
python3 ~/.gemini/config/plugins/better-compact/scripts/user_hooks.py install    # 合并写入，已有文件会先备份
python3 ~/.gemini/config/plugins/better-compact/scripts/user_hooks.py uninstall  # 只移除本插件那一项
```

注册后，主会话的同一次模型调用会被插件 hook 和用户级 hook 各触发一次；`bc_hook.py` 按 `conversationId + invocationNum + initialNumSteps` 去重，第二次直接返回空结果。实测验证（11:05 注册后）：已经存在的子代理也会立即生效（用户级 hooks 热加载）。3 个 worker 的 6 次模型调用对应 6 次钩子调用，都正确识别了角色名、父会话和指派约束；主会话 4 次模型调用触发 8 次钩子调用，去重后每次只处理一次。

## 各模型的压缩阈值（联网资料 + 本机数据交叉验证，2026-12-11）

| 时期/模型 | 阈值 | 依据 |
|---|---|---|
| 2026-11 中旬以前，所有模型 | 256,000 | 客户端硬编码上限（`GetCheckpointConfig` 中的 `0x3E800`，[antigravity-cli#1432](https://github.com/google-antigravity/antigravity-cli/issues/1432)；官方协作者确认是有意设置）；本机 11-11～11-12 的样本约 254K |
| Gemini 4 Hydrogen / Carbon / Neon（含 Orchestrator） | ≈512,000 | 服务端配置上调（[#1586](https://github.com/google-antigravity/antigravity-cli/issues/1586)，社区报告）；本机 11-20 以后的样本中位数约 510K |
| Gemini 3.8 Flash | ≈256,000 | 本机 11-24/25 样本（此时已进入 512K 时期） |
| 思考档位（low/medium/high/xhigh） | 不影响阈值 | 本机 Hydrogen high/xhigh 都在 ~510K；没有资料提到按档位区分 |

标定规则：每个模型、每个家族只用**最近 10 个样本**，这样能跟上服务端的调整；没见过的思考档位按家族回退（例如 `gemini-4-hydrogen-low` 用 `gemini-4-hydrogen`）；再往后用内置先验（Flash 256K、Gemini 4 512K）。旧版日志中缺少模型名的 `?` 样本不参与查找。要手动覆盖时，在 `config.json` 里写 `"modelThresholds": {"gemini-*flash*": 256000}`（通配符匹配，优先于标定结果）。用户侧依然无法修改 Antigravity 本身的阈值（官方回复"not currently user-configurable"；`AGY_CLI_AUTO_COMPACT_OVERRIDE` 只对 CLI 有效，见 [#2293](https://github.com/google-antigravity/antigravity-cli/issues/2293)）。

## 验证与日常使用

```bash
python3 ~/.gemini/config/plugins/better-compact/scripts/bc.py status        # 最近会话的水位、约束、报错、将回注的文件
tail ~/.gemini/antigravity/plugin_data/better-compact/events.jsonl           # 每次注入的记录
ls ~/.gemini/antigravity/plugin_data/better-compact/injections/              # 每次注入的原文
```

在 Antigravity 里也可以直接说"查看 Better Compact 状态"，会走内置 skill。

## 配置

覆盖项写在 `~/.gemini/antigravity/plugin_data/better-compact/config.json`（插件升级后保留，与默认值深度合并），下一次模型调用即生效：

```json
{ "warnPct": 0.6, "critPct": 0.85, "compactDirectives": "保留所有 API 路由签名与数据库表结构", "rehydrate": {"totalTokens": 20000} }
```

临时关闭：设置环境变量 `BETTER_COMPACT_DISABLED=1`，或者在配置里写 `"enabled": false`。卸载：删除 `~/.gemini/config/plugins/better-compact`。

## 局限（如实说明）

- Antigravity 没有开放压缩事件，也没有触发压缩的接口，本插件**无法改变 512K 的强制压缩点，也不能自己触发压缩**。它做的是：压缩前让模型把状态落盘，压缩后把丢失的关键信息确定性地补回去。
- 压缩的检测靠解析 transcript 里的 `CHECKPOINT` 步骤（token 骤降作为兜底）。如果 Antigravity 改了日志格式，需要跟着适配。
- 约束抽取是关键词启发式，会混进少量非约束句。代价只是多几十个 token；需要更稳时请用 `PIN:`。
- 回注的是**当前磁盘**上的文件内容，代表文件现在的真实状态，不是压缩那一刻的状态。
- Hook 通过 `sh -c` 调用 `python3`。如果 Antigravity 的 PATH 里找不到 python3，插件会静默失效（`status` 看不到新的会话状态就是这种情况）。

## 推荐搭配

- 在线工具输出压缩（大日志在进入上下文前就压成摘要卡片，原文落盘）请装 [fxxk-five/antigravity-live-compact](https://github.com/fxxk-five/antigravity-live-compact)。两者互补：它管"进得少"，本插件管"压完不丢"。
- 长期红线仍然建议写在仓库根目录的 `AGENTS.md`：rules 常驻，不参与压缩。

## 参考的开源项目与资料

- [fxxk-five/antigravity-live-compact](https://github.com/fxxk-five/antigravity-live-compact)：PreToolUse 改写、fail-open 设计（阅读了源码）
- [calvinxxw/context-mode-antigravity](https://github.com/calvinxxw/context-mode-antigravity)：Antigravity hooks 组合方式（阅读了源码）
- [v36372/agy-autoresearch](https://github.com/v36372/agy-autoresearch)：从 transcript 检测压缩的思路（阅读了源码）
- [rtk-ai/rtk](https://github.com/rtk-ai/rtk)：失败时保留完整原文（tee）的思路
- Claude Code 压缩机制分析：[finisky](https://finisky.github.io/en/claude-code-context-compaction)、[DEV](https://dev.to/oldeucryptoboi/how-claude-code-manages-infinite-conversations-in-a-finite-context-window-4ld0)
- Codex 压缩配置：[openai/codex#4106](https://github.com/openai/codex/issues/4106)、[codex.danielvaughan.com](https://codex.danielvaughan.com/2026/03/31/codex-cli-context-compaction-architecture/)
- Antigravity 官方 hooks 文档（内嵌于 `language_server` 二进制，本机提取）；相关 issue：[#1317](https://github.com/google-antigravity/antigravity-cli/issues/1317)、[#2458](https://github.com/google-antigravity/antigravity-cli/issues/2458)、[#1442](https://github.com/google-antigravity/antigravity-cli/issues/1442)
