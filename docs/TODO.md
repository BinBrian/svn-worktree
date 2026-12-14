# svn-worktree 演进规划（TODO）

本文档记录 `svn-worktree` 下一阶段的核心架构原则演进与待实施功能规格，用于指导后续实现、文档同步与 `skills/svnwt/` + `evals/` 治理升级。

---

## 核心架构原则演进：差异传递原则（Delta Transfer Principle）

> **顶层约束**：内部设施严格治理，外部空间充分自治，跨空间差异准确传递。
>
> **核心思想**：**差异传递与差异解决分离**。`svnwt` 的职责不是保证每一次合并都成功，而是保证每一次差异传递都是正确的。

> **差异传递原则（Delta Transfer Principle）**
>
> `svnwt` 是跨版本控制体系的差异传递工具，而非独立的合并与冲突管理系统。
>
> `svnwt` 负责差异提取、路径映射、格式转换、传递执行与结果报告的正确性。
>
> 差异进入目标工作区后，由目标版本控制系统提供原生合并与冲突管理能力，由操作者负责后续的冲突解决、恢复、验证和提交。
>
> `svnwt` 不以避免冲突为目标，不以工作区干净为普遍前提，也不接管原生开发生命周期。

### 1. 职责边界

| 职责 | `svnwt` | 原生 VCS（SVN / Git） | 操作者 |
| --- | :---: | :---: | :---: |
| 差异提取与格式转换 | ✓ | | |
| 跨空间路径映射与 External 归属 | ✓ | | |
| 合并风险预告（`--dry-run`） | ✓ | | |
| 调用原生合并 | 调度 | ✓ | |
| 冲突状态登记（`.svn/wc.db` / `.git/index`） | | ✓ | |
| 冲突解决 | | 提供能力 | ✓ |
| 合并前备份与撤销合并 | | 提供能力 | ✓ |
| 测试验证与正式版本提交 | | 提供能力 | ✓ |

### 2. 重新定义“成功”

**冲突不是差异传递失败，而是差异传递之后的一种正常结果。** CLI 输出需要分别表达**传递状态（transfer）**与**合并结果（merge outcome）**，而不是用单一成功/失败混为一谈：

| 场景 | 差异传递状态 | 合并结果 | 归类 |
| --- | --- | --- | --- |
| 所有修改正常合入 | 成功 | 无冲突 | 正常结果 |
| 同文件修改产生原生文本冲突 | 成功 | 有冲突 | 正常结果（交由原生工具） |
| 删除与修改等产生原生树冲突 | 成功 | 有冲突 | 正常结果（交由原生工具） |
| 原生工具拒绝应用差异 | 未完成 | 原生拒绝 | 需操作者处理目标前置状态 |
| 跨 External 中途异常致部分未执行 | 部分完成 | 需检查 | 如实报告已执行/冲突/未执行 |
| 差异提取遗漏、前像错误、路径映射错误、静默丢失目标已有修改 | 失败 | 工具缺陷 | `svnwt` 必须严格拦截与修复 |

### 3. 防御性边界重构

| 应当严格防御（`svnwt` 职责） | 不应额外限制（操作者 / 原生 VCS 职责） |
| --- | --- |
| 差异遗漏与前像错误 | 目标工作区存在未提交修改 |
| 路径映射与大小写/链接逃逸错误 | 目标工作区存在正常开发活动 |
| External 归属错误与跨边界误删 | 合并产生文本或树冲突 |
| 内部 `.svnwt/` 元数据与基线仓损坏 | 操作者是否提前备份 |
| 执行结果与冲突清单失真 | 操作者如何解决冲突或撤销合并 |

### 4. 对 Skill 与 Evals 评估体系的影响

CLI 负责正确传递，Skill 负责指导 Agent 根据用户意图合理使用能力。未来 `skills/svnwt/` 与 `evals/` 的评估核心不再是“是否避免了所有冲突”，而是：

- 是否选择了正确的差异来源、比较起点与目标工作区；
- 是否准确理解并遵守操作者的授权范围；
- 是否完整传递了预期差异；
- 是否正确识别并如实报告原生冲突状态；
- 是否严格避免未经授权的冲突解决、撤销、清理和正式提交。

---

## TODO 1：跨空间原生差异传递与原生冲突登记

目标：以“差异传递原则”重构 `svnwt merge`（取代当前 `git apply --check` + 强制要求目标 `svn` 版本化干净 + 遇冲突整批拒绝的机制），并补齐 `svnwt update` 冲突闭环。

### 1.1 Merge 到原生 SVN 工作副本（Foreign-Repository Merge）

通过 Subversion 原生跨仓库合并（Foreign-Repository Merge）将差异交给 SVN 自身执行三方合并与冲突登记（原生标 `C`、生成 `.working` / `.merge-left.r1` / `.merge-right.r2`、`svn commit` 原生硬拦截、且不写 `svn:mergeinfo`）。

#### 责任与能力边界

| 维度 | 约定 |
| --- | --- |
| 全部 External 分组提前预检（`--dry-run`）与冲突预告 | **保留** |
| External 分组、目录构建、路径/URI 转换正确性 | **`svnwt` 必须保证** |
| 跨工作副本整体原子写入 / 失败自动回滚 | **不保证、不提供**（如实报告各 WC 实际结果） |
| 脏 SVN 工作副本合并前备份与事后撤销 | **由操作者自主决定**，不限制合并、不引入事务回滚系统 |
| 单 WC 正常合并冲突对其他 WC 的影响 | **不阻断**；仅真正执行异常（WC 损坏、I/O 错误、差异构建失败）时停止后续并报告部分执行结果 |

#### 执行流程

1. **依赖检查**：仅在目标为 `svn` 时延迟检测 `svnadmin` 可用性；缺失时明确报错，不影响 `svnwt` 其他命令。
2. **提取净差异并按 SVN WC Root 分组**：复用 `_svn_wc_root()` 将受影响路径按主工作副本与各目录型 External 拆分为独立分组，校验每个目标 WC 的来源身份（主树 `url` + `repository_uuid`）及支持范围（纯文本、无不支持的属性/模式/链接变更）。
3. **构造一次性差异载体（Ephemeral Delta Repository）**：
   - 仅包含该 WC 本次涉及文件的前像（`r1`）、后像（`r2`）及必要父目录，不含无关项目文件，不联网、不重检出正式仓库、不与正式仓库建立历史关系，不对外暴露接口。
   - **子树与目录构造铁律**：
     - **删文件绝不删父目录**：即使某目录在临时仓中因文件全删而变空，`r2` 也只执行 `svn delete <file>`，绝不删除父目录，防止误伤目标 WC 同目录下其他未变动文件。
     - **父目录归属 `r1` / `r2` 判据**：凡在源前像（`base`）中存在，或在目标 WC 中已受版本控制的父目录，均建在 `r1`（避免 `r2` 重复建目录触发假树冲突；若目标 WC 本地删了该目录，则准确触发真实树冲突）；仅既不在 `base` 也不在目标 WC 中的纯新目录才建在 `r2`。
4. **全量原生预检**：对所有分组依次执行 `svn merge --dry-run -c 2 --allow-mixed-revisions <ephemeral_url> <wc>`，汇总预告的修改、新增、删除及潜在文本/树冲突；若指定 `--dry-run`，清理临时仓并输出预告 JSON 后结束。
5. **顺序执行原生合并与结果报告**：
   - 对各分组依次执行 `svn merge -c 2 --accept=postpone --allow-mixed-revisions <ephemeral_url> <wc>`；
   - 通过 `svn status --xml`（固定 UTF-8，避免 Windows 非 UTF-8 locale 下的中文路径乱码）精确采集每个 WC 的实际应用与冲突结果；
   - 按 WC 分组输出状态（`APPLIED` / `CONFLICTED` / `NOT_RUN` / `FAILED`）及总览，分别表达传递状态与冲突摘要，明确后续交由原生 SVN 工具解决。
6. **临时仓生命周期与树冲突惰性清理**（已基于 Subversion 1.15 实测验证）：
   - **无冲突或仅存在文本冲突**：合并结束后**立刻删除**临时仓（文本冲突 `.working` / `.merge-left.r1` / `.merge-right.r2` 全在本地，`svn resolve` 全部 `--accept` 选项均不回连仓库）。
   - **存在树冲突**：Subversion 1.10+ 的智能树冲突解析器（`svn resolve --accept=recommended`、交互式解析及 TortoiseSVN 树冲突对话框）会回连 `.svn/wc.db` 记录的源 URL 查询细节；因此仅在发生树冲突时将该微型 delta 仓暂留于 `.svnwt/merge-deltas/<id>/`，并在后续 `status` / `sync` / `merge` / `doctor` 检测到目标 WC 已无任何树冲突引用该路径时自动惰性 GC 清理。
   - Windows 清理临时仓时需先清除 `db/format` 等只读位再删除。

### 1.2 Merge 到 Git Worktree 与 `update` 闭环

- **Merge 到 Git worktree**：
  - 将缺失的前像/后像 blob 写入 `.svnwt/repo/.git` 对象库，通过原生 `git apply --3way` 执行三方合并；
  - 无冲突时直接合入目标工作区；重叠冲突时由 Git 原生写入 `.git/index` 的 stage 1/2/3（`git status` 显示 `UU`，`git commit` 原生硬拦截，可由原生 `git add` 标解决或 `git reset --merge` 撤回）；
  - 当目标 worktree 存在与补丁重叠的**未暂存**改动导致 `git apply --3way` 报 `does not match index` 时，如实归类为“原生拒绝”并明确提示先 `git add` 或 `git commit` 后重试。
- **`update` 冲突闭环**：
  - 新增 `svnwt update <name> --continue`（确认冲突已解决后完成 merge commit 并同步推进 `.svnwt/state.json` 中的 `worktrees[name].base`）与 `svnwt update <name> --abort`（执行原生 `git merge --abort` 还原）。

### 1.3 验收要点

- `merge → svn`：覆盖无冲突 3-way 合并、叠加合入已有未提交改动的 `svn`、纯文本冲突（含临时仓删后全部 `svn resolve --accept=*` 验证）、3 类树冲突（`edit/delete`、`delete/edit`、`add/add`，含临时仓保留期间 `svn resolve --accept=recommended` 成功及解决后惰性 GC 清理）、删文件保留同目录兄弟文件、新增嵌套目录 vs 已有目录、跨主树与多 External 混合（`APPLIED` + `CONFLICTED` + `APPLIED`）、`--dry-run` 零修改预告、缺失 `svnadmin` 清晰报错、零 `svn:mergeinfo` 污染。
- `merge → worktree`：覆盖无冲突 3-way 合入、已提交/已暂存改动触发原生 `UU` 冲突、未暂存重叠改动原生拒绝提示。
- `update`：覆盖冲突后 `--continue` 推进 `base` 与 `--abort` 完整回退。
- 同步更新 `docs/architecture.md`、`docs/subsystems/patch-exchange.md`、`docs/subsystems/baseline-worktree.md`、`docs/defensive-patterns.md`、`README.md`、`README.zh-CN.md`、`skills/svnwt/` 与 `evals/`。

---

## TODO 2：忽略规则（Ignore / Exclude）一等公民支持

目标：解决 SVN 项目缺少 `.gitignore` 导致 worktree 内运行缓存（如 `__pycache__/`、`*.py[cod]`、构建产物、IDE 缓存）反复成为未跟踪文件并阻塞 `svnwt update` / 污染 `svnwt status` 的问题；同时严守“内部设施严格治理”，**绝不要求用户手改隐藏目录 `.svnwt/repo/.git/info/exclude`**，也不在工作区制造会污染 SVN 的 `.gitignore`。

### 2.1 双层规则 + 托管渲染

将 `.svnwt/repo/.git/info/exclude` 升级为由 `svnwt` 托管渲染的派生文件，包含固定内核项 + 两层受控来源：

1. **内核固定项**：始终包含 `.svn/`。
2. **自动同步层（零配置，随 `init` / `sync` 更新）**：
   - 在 `init` 与 `sync` 时，像读取 `svn:externals` 一样按主树及各 External 递归读取 `svn:ignore` 与 `svn:global-ignores`；
   - **规则转换**：
     - `svn:ignore` 仅作用于属性所在目录单层，目录 `dir` 下的 `<pat>` 转换为 `/dir/<pat>`（根目录为 `/<pat>`）；
     - `svn:global-ignores` 作用于属性所在目录及全部子目录，目录 `dir` 下的 `<pat>` 转换为 `/dir/**/<pat>`（根目录为 `<pat>`）；
   - 写入 `.git/info/exclude` 的受控托管区块（每次 `sync` 幂等覆盖更新）；
   - `sync` 暂存基线时继续使用 `git add --all --force`，确保 SVN 实际已受版本控制的文件始终忠实保留在基线中。
3. **本地补充层（用户私有/工具缓存规则）**：
   - 提供 CLI 管理命令：
     - `svnwt ignore list`：列出当前生效的同步规则与本地自定义规则；
     - `svnwt ignore add <pattern>...`：追加本地忽略规则并重渲染 `.git/info/exclude`；
     - `svnwt ignore remove <pattern>...`：移除本地忽略规则并重渲染 `.git/info/exclude`；
   - 本地补充规则持久化存储在 `.svnwt/state.json`（随 `state.json` 校验与锁保护），不污染工作区文件、不进入 `diff` / `merge`。

### 2.2 与 `remove` / `update` 生命周期协同

- `svnwt update`：被忽略的运行缓存不再触发脏工作区拦截；仍保留“新基线与本地忽略文件存在路径冲突时拒绝覆盖”的防护。
- `svnwt remove`：
  - 默认行为保持安全（拒绝删除含修改、未跟踪或忽略文件的目录）；
  - 新增显式选项 `svnwt remove <name> --clean-ignored`：当工作区**不存在任何未提交修改、未跟踪代码或隐藏索引标记，仅剩被忽略文件**时，允许先清理忽略文件再移除 worktree。

### 2.3 验收要点

- `init` / `sync` 正确同步主树与 External 上的 `svn:ignore`（非递归）与 `svn:global-ignores`（递归），验证同目录生效、子目录边界准确，且已被 SVN 跟踪的匹配文件不丢失；
- `svnwt ignore add / list / remove` 幂等持久化并立即对所有 worktree 生效（如 `__pycache__/`、`*.py[cod]` 不再阻塞 `update`）；
- `svnwt remove --clean-ignored` 仅清理纯忽略缓存，存在未跟踪代码或未提交改动时仍严格拒绝。

---

## 建议实施顺序

1. **第一批（低风险立即可用）**：TODO 2（Ignore 一等公民 + `remove --clean-ignored`）与 `update --continue / --abort`。
2. **第二批（核心架构升级）**：TODO 1（`merge` 双端原生差异传递：SVN Foreign-Repository Merge + Git `apply --3way` + 新 CLI 结果结构）。
3. **第三批（文档与评估体系对齐）**：将“差异传递原则”正式升格写入 `docs/architecture.md`、`docs/subsystems/`、`docs/defensive-patterns.md`、`README*.md`，并同步更新 `skills/svnwt/` 与 `evals/` 用例。
