# TopicDock

*Your topics live in one dock — plug in Claude Code, Cursor, Codex, or OpenCode anytime to continue.*

[English](README.md)

**TopicDock 是一个零依赖的个人主题记忆底座：你的讨论、结论和进度按「主题」存成 Markdown 账本，换任何 AI Agent 客户端都能接着做。**

## 为什么需要 TopicDock

在 Claude Code 里聊了一半的方案，换到 Cursor 就得从头解释；在 Codex 里拍板的结论，OpenCode 并不知道。原因是进度被绑在各客户端自己的「会话（Session）」里，而会话换个窗口、换个客户端就断了。

TopicDock 把记忆的单位从客户端绑定的「会话」换成你自己拥有的「主题（Topic）」。主题以普通 Markdown 文件保存（`topics/<topic-id>.md` + `hops/hop-NNN.md`），由你的 Agent 通过 `topicdock` 命令读写，不属于任何客户端。Claude Code / Cursor / Codex / OpenCode 都能随时挂载同一个主题，读到完整的结论、被排除的方案、待决问题和当前断点，然后接着干。

引擎只用 Python ≥ 3.9 标准库，没有第三方依赖；唯一的可执行文件是单文件 `scripts/topicdock.py`。

## KnowledgeDock

同一仓库还内置姊妹产品 **KnowledgeDock**（18 个顶层子命令，命令 `knowledgedock`）：一个「人读优先」的常青知识库。每篇文档都是普通 Markdown（`docs/<slug>.md`），是唯一事实源——只允许经带守卫的 `knowledgedock` 命令（`write` / `capture` / `book` / `merge` / `delete`）写入，本地索引为派生物、可重建。若你用过旧版 TopicDock 库中的知识维（`~/.topicdock/knowledge/`），`knowledgedock migrate-topicdock` 会将其迁移到 knowledgedock 库，且绝不改动遗留源目录。三个产品共用同一条一键安装命令（`--tool all` 为默认；`--tool topicdock` 只装 topicdock），完整 `knowledgedock` 命令契约见 [`tools/knowledgedock/references/kd-cli-contract.md`](tools/knowledgedock/references/kd-cli-contract.md)。

## ExperienceDock

第三个姊妹产品 **ExperienceDock**（15 个顶层子命令，命令 `experiencedock`）是个人经验记忆库：以实体/教训 Markdown 记录你的偏好、环境特定事实与可复用教训——属于个人或特定环境、而非普世的记忆。运行 `experiencedock --help` 查看命令总览，完整契约见 [`tools/experiencedock/references/ed-cli-contract.md`](tools/experiencedock/references/ed-cli-contract.md)。

## 核心特性与概念

- **正交双轨账本（`[C/R/Q]` + `[A]`）**：认知与定论轨记录已拍板结论 `[C]`、已排除或被推翻的方案 `[R]`、待决问题 `[Q]`；行动与进展轨记录会话级阶段行动 `[A]`（`[ ]` 待办 / `[~]` 进行中断点 / `[x]` 已完成）。没有任何生命周期状态机，主题只要没删除，就永远平权、随时可续、随时可推翻。
- **双层 Markdown 账本 + 派生本地索引**：
  - `topics/<topic-id>.md` 是当前态的单页全景，行尾自动附带演进短标，如 `(H001→H003)`。
  - `hops/hop-NNN.md` 保存每一跳（hop，一次保存产生的增量）的证据块与头部快照。
  - `topicdock.db` 是派生的本地 SQLite 索引，用于快速检索与回滚；丢了可以从 Markdown 文件 100% 冷重建。
- **向上冒泡就近寻址**：从当前工作目录逐级向父目录找 `.topicdock/`（或指针文件 `.agents/topicdock.json`），先找到哪一级就用哪一级；都没有就回退到全局库：若存在全局指针 `~/.agents/topicdock/config.json` 则用它指定的路径，否则用默认的 `~/.topicdock/`；仍然没有则返回 `UNINITIALIZED_STORE`（退出码 3），引导建库。
- **锚点凭证行（`⚓`）**：每次 `topicdock save`（或 `topicdock merge`）保存后，主 Agent 在回复末尾回显 `⚓ TopicDock: <topic-id> (<head_hop>@<base_sha前6位>)`。同一会话未压缩时不用重复查库；长会话发生上下文压缩（Compaction，旧对话被裁剪）后，凭这一行重调 `topicdock use <id>` 即可恢复完整上下文。
- **乐观并发校验（`STALE_BASE`）**：多个 Agent 窗口并发保存时，谁也不会静默覆盖谁。当一次保存的 `(base_hop, base_sha)` 已过期，`topicdock save` 返回 `STALE_BASE`（退出码 4）：若你的改动与新内容没有重叠（`auto_absorbable: true`），换成 `current_head` 与 `current_sha` 重发即自动吸收；若存在冲突（`auto_absorbable: false`），由你选择分叉成新主题（`--fork-as <new_id>`），或在当前 head 之上重放（`--force-merge`）。
- **启动自愈与 3 步防呆回滚（`topicdock doctor` / `topicdock undo`）**：除 `topicdock init` 外的每条命令启动时都会检查账本完整性，能由 `topicdock.db` 与 `hops/` 重放还原的损坏会自动修复（也可用 `topicdock doctor --rebuild` 强制 100% 冷重建）；无法修复或被改动了 `topic_id` 的文件会被清除，健康主题不会被拖累。`topicdock undo` 回滚 3 步回滚栈（`save`、`amend`、`merge`、`delete`）中最近的一条，前提是没有更新的存活跳依赖它；条目编号与跳编号不会复用被撤回的编号。

**`topicdock match` 依赖 SQLite 编译期启用 FTS5。** FTS5 全文索引模块需编译进 Python 解释器链接的 SQLite 中。CPython 官方构建与 macOS / Linux 主流发行版构建默认包含 FTS5（本机 3.9.6 / SQLite 3.43.2 与 3.13 / SQLite 3.53.4 均实测启用）。缺少 FTS5 时，`topicdock match` 报 `ERROR`（退出码 1）、`topicdock doctor` 报 `match_index: unavailable`，其余命令不受影响。若回滚到旧版 TopicDock 引擎，请先运行 `topicdock doctor --rebuild` —— 否则旧版 `topicdock match` 对正文关键词会静默返回空结果，标题子串查询仍会命中。

## 三支柱工作流（Read / Trace / Write）

Agent 遵循三条习惯，安装器会把它们作为简短的常驻守则注入。完整的工作流契约见 [`SKILL.md`](tools/topicdock/SKILL.md)。

- **Read（挂载主题）**：Agent 在会话开启首个话题、你点名某个主题或你切换主题时，通过 `topicdock use`、`topicdock match` 或 `/topicdock` 挂载主题。同一会话同一角色的后续轮次直接对话，0 次重复查库；上下文压缩后，凭上一条消息中的 `⚓` 行恢复主题。
- **Trace（追根溯源）**：回答关于已有 `[C]`、`[R]`、`[Q]` 或 `[A]` 条目的问题之前，Agent 会先运行 `topicdock trace <topic_id> <item_id>`，从 `hops/hop-NNN.md` 拉取完整的历史证据，而不是凭一句话摘要臆测。
- **Write（在自然收敛点沉淀）**：只有顶层主 Agent 才运行 `topicdock save`。它在 4 个自然收敛点（达成或推翻定论、浮现待决问题、行动完成或停在断点、话题切换或收尾）当轮回复前保存：同会话同 `actor` 用 `--amend`，跨会话或切换 `actor` 则新建一跳；回复末尾回显 `⚓` 行。切勿手改 Markdown 文件。

```bash
topicdock match --topic jwt --topic 刷新令牌      # 按关键词检索候选主题
topicdock use auth-refactor                        # 挂载：返回账本全文 + head_hop + 完整 base_sha
topicdock trace auth-refactor C2                   # 追根：C2 的全部历史证据块与去向
topicdock save --stdin --json --amend < payload.json   # 同会话增量：原地更新当前跳
```

**全局参数**可放在子命令前或后：

- `--json`：输出缩进 JSON。
- `--store-dir <dir>`：显式指定库目录。
- `--workspace <dir>`：覆盖寻址起点（默认当前目录）。

完整的 Agent 工作流契约见 [`SKILL.md`](tools/topicdock/SKILL.md)；全部 13 个顶层子命令、JSON 载荷/输出 Schema 与退出码 `0–7` 见 [`references/cli-contract.md`](tools/topicdock/references/cli-contract.md)。

## /topicdock 单命令入口

安装后（见下文），在客户端直接输入 `/topicdock` 即可挂载/切换主题（单一命令，不用命令族）。`/topicdock` 会作为命令文件安装到 `claude`（`~/.claude/commands/topicdock.md`）和 `opencode`（`~/.config/opencode/commands/topicdock.md`）；在 `cursor`（2.4+）、`codex` 和 `grok` 上，由 skill 自身承载入口（Grok CLI 会把 skill 暴露为 `/name` 斜杠命令）。

- **带参直通**：`/topicdock <id|序号>` → 直接调 `topicdock use <id|序号> --trace auto` 挂载目标主题（同时载入所有未决 `[Q]` 与 `[~]` 断点的完整历史），返回账本正文后按三支柱工作流继续。
- **无参引导**：`/topicdock` → 调 `topicdock use` 无参引导流，按库内主题数分三种情形：
  - **0 个主题**：引导你说明课题并新建建档。
  - **恰好 1 个**：直通挂载。
  - **≥ 2 个**：展示第 1 页列表，列表行在上，格式 `序号 | 标题 | id | 更新时间`，底部是自然语言操作提示，按列表实际状态收敛：
    - 回复序号挂载；
    - 回复 `删 <序号>` 先出删除预览，经你显式回复该主题的 topic_id 确认后才真正删除；
    - 有后续页时可回复「下一页」或「全部」；
    - 直接给关键词则按关键词过滤。

  列表只用于选择与删除。
- **参数传递**：命令后的附加文字会传给 Agent。若形如 `<id|序号>`，Agent 直接调 `topicdock use <id|序号> --trace auto`；否则回退到上面的无参引导流。

重装会升级 TopicDock 管理的命令文件，卸载会将其删除；你自己创建的同名自定义文件不会被改动：安装时会提示并跳过，**绝不静默覆盖**。

## 跨窗口同步钩子与轮末保存守卫

为支持钩子的宿主安装 TopicDock 后，独立探针脚本（`topicdock_hook.py`）会在钩子事件时运行，履行两项职责（完整契约见 [`references/cli-contract.md`](tools/topicdock/references/cli-contract.md) §9–§10）：

- **跨窗口同步指针**。每次提交 prompt 时（OpenCode V2 经薄插件、TRAE 经 `hooks.json`），让已挂载主题的前提在跨窗口时保持新鲜——零额外用户轮次：
  - **稳态零开销**：当没有其他窗口改动你挂载的实体时，探针返回 0 字节、不注入任何内容——0 注入 token、0 额外工具步骤、不破坏 prompt 缓存。OpenCode 插件桥接上限 500ms。
  - **有变化时只注入一条仅含 ID 的指针**：注入一行 `[TopicDock sync] …`（≤600 字符），只携带经校验的 ID（主题/跳/条目 id）——绝不携带存储正文，绝不携带 CAS 凭证——并附上应重跑的权威命令，例如 `auth-refactor advanced H001->H005 -> topicdock use auth-refactor --trace auto`。Agent 会在同一轮内执行该重挂载，在新鲜前提下继续。
- **轮末遗忘保存守卫**（四个已接线宿主：OpenCode V2、TRAE/TRAE-CN、Claude Code、Cursor——Grok Build Desktop 随 cursor 适配器一并接线）。轮末时，已挂载主题若有实质性未保存工作，会收到**一次有界的救援续轮**——每个用户轮最多 1 次，且救援文本始终允许在未触及收敛节点时回复一行 no-op。真实执行 `topicdock save` 会把退避计数清零；连续谢绝后退守卫自适应退避（6 → 12 个实质轮之间再救援，随后静默，仅保留 1 次有界的收尾逃生口）。**未挂载**的会话越过实质性工作阈值时收到 1 次被动提醒（0 额外轮次）加一次独立的、仅一次的极端单轮救援。救援在已接线宿主上有意延长一轮——这正是它的用途；它绝非陷阱，也绝非循环。
- **双退出通道**。安装期：`--no-stop-guard` / `--with-stop-guard`（裸 `--upgrade-only` 升级保持已持久化的选择；`--with-stop-guard` 可为已退出的客户端重新接线）。运行期：kill switch `TOPICDOCK_STOP_GUARD=0`（也接受 `false` / `off` / `no`，大小写不敏感）。
- **处处 fail-open**。同步指针与所有钩子的全部失败路径（脚本被删、解释器缺失、锁争用、存储忙、数据库损坏）一律退出码 0 且不注入任何内容；稳态永远不会阻塞 prompt。钩子状态是咨询性的：`topicdock doctor` 在顶层 `sync_hook` 检查中报告已装钩子的健康状态（缺脚本/配置失效诊断），且不改变退出码。
- **Cursor 没有注入前提示同步指针的能力**（Layer-1 回退）：在 Cursor 上，跨窗口新鲜度只依赖 [`SKILL.md`](tools/topicdock/SKILL.md) 中的工作流纪律本身——但 Cursor 是轮末保存守卫宿主（轮次打点、工具后观察、stop 救援）；Grok Build Desktop（cursor 适配器）同样如此。
- **TRAE 说明**：钩子可能需要本地/受许可的运行模式才能读取存储并写入水位；全新或子代理会话没有已记录的水位时不会注入任何内容。`topicdock doctor` 的 `sync_hook` 检查会给出缺脚本或配置失效的诊断——缓解手段是诊断可见性，而非静默失败。

## 安装指南

**环境要求**：Python ≥ 3.9，仅标准库，无需 `pip install` 任何东西。

**一键安装**（终端直接执行，或在 AI Agent 聊天里粘贴发送）：

```bash
curl -fsSL https://raw.githubusercontent.com/Arrowyi/topicdock/main/scripts/install.sh | bash
```

- 想先审查脚本再执行：`curl -fsSL https://raw.githubusercontent.com/Arrowyi/topicdock/main/scripts/install.sh | less`（纯文本，无压缩无混淆）。
- 在 AI Agent（Claude Code / Cursor / OpenCode / Codex / TRAE）聊天里，把上面这条命令原样粘贴发送即可，Agent 会执行它完成安装。
- **一行安装，任意客户端组合**：加 `--client auto` 安装本机检测到的所有宿主；用逗号列表精确指定（`--client opencode,cursor,trae`）；或单个名称（`--client cursor`、`--client grok`、`--client trae`、TRAE 中国版用 `--client trae-cn`）。不带参数时自动升级本机已装客户端（保留其既有钩子状态）。一个都没装过时会打印全部客户端示例命令并以退出码 2 结束，请带 `--client` 重跑。`--with-hooks` / `--no-hooks` 显式控制钩子接线；裸升级绝不给未接钩子的安装静默新增钩子。`--no-stop-guard` / `--with-stop-guard` 退出/重新启用轮末保存守卫（裸升级下粘滞保持）。
- 安装会把常驻唤醒守则块注入**当前工作目录**下的 `<cwd>/AGENTS.md`（`opencode` / `codex`；`cursor` 与 `grok` 改用用户级全局守则文件 `~/.cursor/rules/topicdock.mdc`、`~/.grok/rules/topicdock.md`，含去重，详见下文说明，在任意工作区均加载；`claude` 为 `<cwd>/CLAUDE.md`；`trae` / `trae-cn` 为 `<cwd>/.trae/rules/topicdock.md`，两个 TRAE 构建共享）。请在项目根目录运行安装命令，这样守则才会落在你项目根的守则文件里。注入内容含你本机的引擎调用路径，重复运行只会原地更新守则块（幂等），可以放心重跑；卸载时按其余已装客户端探测式保留或移除。

**从源码安装**，克隆仓库后运行：

```bash
python3 scripts/install.py --client claude|opencode|cursor|codex|trae|trae-cn|grok|auto|all [--dest <dir>] [--with-hooks|--no-hooks] [--no-stop-guard|--with-stop-guard] [--uninstall]
```

`install.py` 会依次完成：

`scripts/topicdock.py` 与 `scripts/topicdock_hook.py` 均为构建生成产物（由 `scripts/build.py` 生成，已 gitignore）；从全新源码克隆安装时会自动重建。

1. 把 `tools/topicdock/SKILL.md`、`tools/topicdock/references/` 和引擎（`scripts/topicdock.py` + 同步钩子探针 `scripts/topicdock_hook.py`）复制到对应客户端的技能目录。
2. 向 `<cwd>/CLAUDE.md`（`claude`）或 `<cwd>/AGENTS.md`（`opencode` / `codex`；`trae` / `trae-cn` 为 `<cwd>/.trae/rules/topicdock.md`，两个 TRAE 构建共享）幂等注入常驻唤醒守则块；`cursor` / `grok` 则写入用户级全局守则文件：`~/.cursor/rules/topicdock.mdc`（`alwaysApply: true`）/ `~/.grok/rules/topicdock.md`（与 cursor 守则去重）。
3. 为 `claude` 与 `opencode` 安装 `/topicdock` 命令文件（见下表）。`--dest <dir>` 表示装到默认客户端位置之外的目录，同时把命令文件根重定向到 `<dest>/<client>/commands/`、共享守则重定向到 `<dest>/rules/`、全局守则重定向到 `<dest>/<client>/rules/`，并跳过全局库的创建。
4. 为支持钩子的客户端接线同步钩子（OpenCode 插件目录并记录解释器/脚本绝对路径；TRAE `~/.trae[-cn]/hooks.json` 的 `SessionStart` + `UserPromptSubmit` 条目，幂等 JSON 合并）——除非给定 `--no-hooks`；POSIX 钩子命令是 `{ ... || true ; }` 花括号组（PowerShell 保持 `& ... ; exit 0`），脚本被删或解释器缺失时绝不会阻塞 prompt。对四个守卫宿主还会接线轮末保存守卫（Claude Code `~/.claude/settings.json` 与 Cursor `~/.cursor/hooks.json` 的 stop 事件；TRAE `PostToolUse` + `Stop` 条目；OpenCode 插件的轮末钩子），`--no-stop-guard` 跳过并持久退出该客户端。
5. 在 `~/.local/bin/topicdock` 建立指向已安装引擎的符号链接（该目录需在 `PATH` 中；不可写时会打印 `alias` 提示）。
6. 未指定 `--dest` 时，末尾自动建立/确认全局库 `~/.topicdock/`（幂等）。

`--uninstall` 反向清理：技能目录、TopicDock 管理的命令文件、守则块、符号链接；记忆文件里守则块以外的内容保留。卸载绝不删除你的主题数据库。

各客户端技能与命令文件落位（`--client` 取值同第一列）：

| 客户端 | 技能目录 | 命令文件 | 同步钩子 |
|---|---|---|---|
| `claude` | `~/.claude/skills/topicdock` | `~/.claude/commands/topicdock.md` | `~/.claude/settings.json`（`SessionStart` / `UserPromptSubmit` / `PostToolUse` / `Stop`；仅 topicdock） |
| `opencode` | `~/.config/opencode/skills/topicdock` | `~/.config/opencode/commands/topicdock.md` | V2 插件 `~/.config/opencode/plugins/topicdock/`（轮末保存守卫随同一插件） |
| `cursor` | `~/.cursor/skills/topicdock` | 无（由 skill 承载入口） | `~/.cursor/hooks.json`（五个扁平事件；仅 topicdock；仍无注入前提示的同步指针） |
| `grok` | `~/.grok/skills/topicdock` | 无（由 skill 承载入口） | — |
| `codex` | `<cwd>/.agents/skills/topicdock` | 无（由 skill 承载入口） | — |
| `trae` | `~/.trae/skills/topicdock` | `~/.trae/commands/topicdock.md` | `~/.trae/hooks.json`（`SessionStart` + `UserPromptSubmit` + `PostToolUse` + `Stop`） |
| `trae-cn` | `~/.trae-cn/skills/topicdock` | `~/.trae-cn/commands/topicdock.md` | `~/.trae-cn/hooks.json`（`SessionStart` + `UserPromptSubmit` + `PostToolUse` + `Stop`） |

说明：

- 安装/卸载 `cursor`（或 `all`）时，会自动清理旧版 TopicDock 管理的 `~/.cursor/commands/topicdock.md`；你自己创建的同名文件不会被改动，`--dest` 模式下该清理仅作用 `<dest>/cursor/commands`。
- `codex` 技能目录是唯一的项目级共享根 `<cwd>/.agents/skills/topicdock`；`<cwd>/AGENTS.md` 守则块由 `opencode` / `codex` 共注，`<cwd>/.trae/rules/topicdock.md` 守则块由 `trae` / `trae-cn` 共注。卸载任一方时按同组其余客户端**探测式**保留或移除；`<cwd>/CLAUDE.md` 的块仅属 `claude`。
- `cursor` 与 `grok` 不再写 `<cwd>/AGENTS.md`，改用用户级全局守则文件：`~/.cursor/rules/topicdock.mdc`（`alwaysApply: true`，任意工作区均加载）与 `~/.grok/rules/topicdock.md`。Cursor 会为 topicdock 接线轮末保存守卫钩子（见上表），但仍无注入前提示的同步指针；grok 不接任何钩子。**去重**：当 cursor 守则含 TopicDock 块、且 Grok CLI 的 cursor 规则兼容加载确信开启（环境变量 `GROK_CURSOR_RULES_ENABLED`，否则 `~/.grok/config.toml` 的 `[compat.cursor] rules`，默认开启）时，不再写 grok 文件（Grok CLI 已加载 cursor 守则）；任何不可读或有歧义的设置都 fail-safe 倾向于写入，卸载 `cursor` 而 `grok` 仍在时会重建 grok 守则。修改 `[compat.cursor] rules` 后请重跑 `install.py --client grok`。同名但不含 TopicDock 标记的文件绝不覆盖（安装会提示，`--verify` 报失败）；符号链接的守则文件保持为符号链接；升级只替换 TopicDock 块；卸载仅在没有你自己的内容残留时才删除文件。安装/卸载 `cursor` 时还会迁移 `<cwd>/AGENTS.md` 中遗留的 cursor 所属块（移除，或改指向已装的 `opencode` / `codex`），其他客户端所属的块绝不触碰。`--dest` 下守则落 `<dest>/<client>/rules/`，Grok 配置只读 `<dest>/grok/config.toml`，忽略环境变量，且跳过遗留迁移。
- `topicdock` 符号链接运行的是 `PATH` 中找到的 `python3`，它必须 ≥ 3.9。如果默认的 `python3` 低于 3.9，或 `~/.local/bin` 不在 `PATH` 中，请用指定的 Python ≥ 3.9 解释器直接调用引擎，例如 `python3.11 <技能目录>/scripts/topicdock.py <子命令>`。
- TopicDock v1 面向 macOS / Linux（一键安装脚本是 bash）；Windows 用户请经 WSL（Windows 的 Linux 子系统）使用一键安装，或走上方「从源码安装」。

## 快速上手

最小闭环：建库 → 保存首个主题 → 挂载与追根。

```bash
# 1) 初始化存储库（global = ~/.topicdock/，local = <cwd>/.topicdock/），可重复执行
topicdock init --scope global

# 2) 首次保存建档：base_hop 为 null 即新建主题，本例创建 C1 与 A1
topicdock save --stdin --json <<'EOF'
{
  "topic_id": "auth-refactor",
  "title": "认证模块无状态 JWT 改造",
  "base_hop": null,
  "session_id": "ses-01",
  "actor": "opencode/architect",
  "summary": "敲定无状态 JWT 方案，开始实现刷新端点",
  "next_focus": "完成 Refresh Token 旋转逻辑",
  "mutations": [
    {"op": "create", "track": "C", "statement": "采用无状态 JWT + Refresh Token 旋转",
     "evidence_status": "inferred", "basis": "网关无共享会话存储"},
    {"op": "create", "track": "A", "state": "~", "statement": "实现 /refresh 端点",
     "basis": "路由已完成，待写旋转逻辑"}
  ]
}
EOF
# 返回 head_hop 为 H001 的 JSON，其 echo 字段即回显行：
# ⚓ TopicDock: auth-refactor (H001@<sha6> 新建 | +1[C] +1[A])

# 3) 之后在任意客户端、任意会话：挂载并追根
topicdock use auth-refactor
topicdock trace auth-refactor C1
```

库不存在时，除 `topicdock init` 外的所有命令都会以退出码 3（`UNINITIALIZED_STORE`）结束。用一键安装脚本安装时全局库已自动建好，`topicdock init` 本身也是幂等的。

之后在该主题上再次保存时，把 `base_hop` 设为 `H001`，`base_sha` 设为 `topicdock use` 或 `topicdock save` 返回的完整 `base_sha`。

### `⚓` 回显行

`topicdock save` 与 `topicdock merge` 返回的 `echo` 字段是锚点凭证行的权威来源，共有三种格式：

- **新建主题：** `⚓ TopicDock: <id> (<head_hop>@<sha6> 新建 | +1[C] +1[R] +1[A])`。其中 `+n[轨道]` 各段统计该轨道新建的条目数。
- **封板降级：** `⚓ TopicDock: <id> (<old> 已封板 → 自动新建 <head_hop>@<sha6> | +1[C] +1[A])`。上一个 head 跳已封板时，保存会自动新建下一跳并输出这一行。
- **常规 / amend / merge：** `⚓ TopicDock: <id> (<head_hop>@<sha6> | …)`。`--amend` 保存时带 ` amend` 段；没有新增条目时输出 `无新增条目`。

*注：引擎运行时 `status`/`echo`/`hint` 文案与 Markdown 账本协议字面量使用固定中文标识。*

## 本地数据与隐私契约

所有主题账本（`topics/<topic-id>.md`、`hops/hop-NNN.md`）和派生的 SQLite 索引（`topicdock.db`）100% 存放在你的本地磁盘上：项目库在 `<cwd>/.topicdock/`，全局库在 `~/.topicdock/`，也可以是通过 `topicdock init --path` 配置的自定义本地路径。`topicdock` 引擎只使用 Python 标准库，不发起任何网络请求，也不上传任何遥测数据。

## 常见问题（FAQ）

**我可以手动编辑这些 Markdown 文件吗？**
不可以。`topics/<id>.md` 与 `hops/hop-NNN.md` 只允许经 `topicdock` 写入，任何手动修改都视为文件破坏。TopicDock 会尝试用 `topicdock.db` 与 `hops/` 重放还原该主题；做不到，或者你改了 `topic_id`，该主题会被清除。如果已经改过，请立即运行 `topicdock doctor`。

**两个 Agent 窗口同时保存同一个主题会怎样？**
谁也不会覆盖谁。基准过期的那个窗口会收到 `STALE_BASE`（退出码 4）：如果它的改动与较新的改动没有重叠，换新基准重发即可吸收；有重叠则由你选择分叉成新主题（`--fork-as`）还是覆盖（`--force-merge`）。详见[核心特性与概念](#核心特性与概念)。

**卸载会删除我的主题吗？**
不会。卸载只移除技能目录、TopicDock 管理的命令文件、注入的守则块和 `topicdock` 符号链接，绝不删除你的主题数据库。

**Windows 上怎么用 TopicDock？**
TopicDock v1 面向 macOS / Linux。Windows 用户请在 WSL 中运行一键安装，或用 `python3 scripts/install.py`（Python ≥ 3.9）从源码安装。

**可以对 `.topicdock/` 做版本控制或备份吗？**
库由普通文件组成，任何备份或同步工具都能用。`topicdock.db` 是派生物，可用 `topicdock doctor --rebuild` 从 Markdown 重建；`topics/` 与 `hops/` 才是事实来源，所以请备份整个库目录。关联文件（`artifacts` 条目）只是指向外部文档（如设计或计划文档）的路径引用，库里并不保存这些文档的正文副本，所以库备份里只有引用，没有这些文档本身。各存储库彼此独立，且只有 topicdock 能写入存储库，因此请勿手动把两份库副本里的文件混合合并。

## 延伸文档

- [`SKILL.md`](tools/topicdock/SKILL.md)：常驻 3 行唤醒守则与主 Agent 完整工作流契约
- [`references/markdown-spec.md`](tools/topicdock/references/markdown-spec.md)：`topics/<id>.md` 与 `hops/hop-NNN.md` 的精确语法、转义规则与冷重建不变量
- [`references/cli-contract.md`](tools/topicdock/references/cli-contract.md)：13 个顶层子命令参数、JSON 输入/输出 Schema、退出码（`0–7`）、`STALE_BASE` 吸收协议、同步钩子/探针契约与多客户端安装器参数
- [`tools/knowledgedock/references/kd-cli-contract.md`](tools/knowledgedock/references/kd-cli-contract.md)：`knowledgedock` 命令契约——全部 18 个子命令、参数、JSON Schema 与退出码
- [`tools/experiencedock/references/ed-cli-contract.md`](tools/experiencedock/references/ed-cli-contract.md)：`experiencedock` 命令契约——全部 15 个子命令、参数、JSON Schema 与退出码
- [`README.md`](README.md)：本页的英文版
