# svn-worktree 演进规划（TODO）

**本阶段冻结功能范围，保留 SVN 与 Git worktree 的双向差异传递。** 优先修复静默漏传和误报成功，再补齐异常、中断与预演的结果报告。无法确认全部成功时，不得报告全部成功。

## 双向差异传递的验收标准

1. **不漏传**。完整识别受支持且在选择范围内的源端差异。
2. **不误传**。只传递选定路径、正确来源的内容，保持主树与 External 归属准确。
3. **不误伤**。保护用户已有修改、暂存内容和版本控制元数据。
4. **不误报**。区分未启动、已完成、冲突和结果不确定。正式应用启动后无法确认结果时，报告 `incomplete`。
5. **可核查**。保留已确认的分组结果、冲突、拒绝、跳过和异常。未知数量不得写成零。
6. **不越权**。由用户决定如何解决冲突、撤销修改和提交。

遇到新边界情况时，先判断违反了哪条标准。若六条均满足，且行为属于已声明的原生工具限制，就接受该限制，不再增加兼容逻辑。

## 历史验收记录（截至 `4a4b6b0`）

下列补丁拒绝、跳过及 `.svnpatch.rej` 条目只描述旧版 `svn patch` 引擎。现行契约见[差异交换](subsystems/patch-exchange.md)和下方架构决策。

使用临时 SVN 仓库和 Git worktree 核对文件、索引、stdout JSON、stderr 提示和退出码。原生用例覆盖补丁拒绝、索引锁失败、冲突和 External 分支差异。缺失通知、冲突伴随错误和 Ctrl+C 通过注入输出或异常验证，见[可靠性回归用例](../tests/test_transfer_reliability.py)。

### P0 防止静默漏传和误报成功

- [x] **按选定路径传入 Git**。目标分支的文件或目录改名不得重定向写入。验证同名忽略文件在应用和撤销后内容不变，出现计划外暂存或冲突路径时报告 `incomplete`。
- [x] **统一 SVN 来源的路径匹配规则**。安全检查和差异筛选采用相同的大小写语义，并在读取内容前过滤。在大小写不敏感的文件系统上，`Src/Login.py` 有改动时，`svnwt diff svn --path src` 和 `svnwt merge svn feature-a --path src` 都应选中该文件，保留原始拼写。覆盖大小写敏感环境和相邻目录，避免扩大选择范围。
- [x] **保守判定 SVN 补丁结果**。即使原生退出码为 `0`，仅有 `rejected hunk`、`Skipped` 或表明存在冲突的摘要也应报告 `incomplete`，正式应用返回非零退出码。保留可确认的路径和拒绝文件，明细缺失时说明无法确认，不输出“0 个拒绝、0 个跳过”。无需仿真完整的 SVN 输出格式。

### P1 保留执行错误和中断现场

- [x] **保留 Git 写入阶段的结果**。迁入已有 worktree 前核验工作区干净。从临时提交构造开始，清理失败、索引锁错误或状态查询失败均保留分组并报告 `incomplete`。`create --from-svn` 从开始创建 worktree 起保留同样的记录。
- [x] **区分单纯冲突与伴随错误的冲突**。仅确认原生冲突时返回 `conflicted`（退出码 `3`）。若另有执行错误或无法确认其余结果，返回 `incomplete`（退出码 `1`），同时保留已知冲突明细和错误信息。
- [x] **在 Ctrl+C 中断后尽量输出结构化结果**。正式应用期间捕获中断时，保留退出码 `130`，输出 `incomplete` JSON。以主树和 External A 已完成、B 执行中、C 尚未启动为例，保留前两组结果，明确 B 结果未确认，C 标为 `not_run`。仅使用当前进程掌握的信息，不引入持久化事务或自动回滚。

### P2 澄清来源和预演语义

- [x] **核验 SVN 反向传递的来源身份**。在 `svn -> worktree` 正式应用前及预演时，对照目标基线清单，拒绝主树及受影响 External 的 URL、仓库 UUID 等身份不符或无法核实的情况。覆盖同仓库不同分支，避免把单纯的版本差异当作来源错配。
- [x] **明确预演状态与退出码的含义**。核对 CLI、文档和 Agent 指引对 `dry_run`、`status` 与退出码的解释。SVN 预演有拒绝、跳过或无法确认的结果时，`incomplete` 的退出码由 `0` 改为 `1`。Git 的 `planned` 仅表示只读检查通过。脚本不得仅凭退出码 `0` 推断已写入或正式应用必定成功。

### 复审补充验收

- [x] Git 来源的索引检查、差异筛选与补丁生成按同一大小写规则选择路径。
- [x] SVN 目标文件删除最后一个属性仍会触发保护，相关文件和祖先目录的属性冲突阻止写入。
- [x] 写入前确认删除范围，写入后复核实际删除通知。出现意外删除时报告路径并停止后续分组。
- [x] SVN 文本、属性、树冲突统计任一非零都不能报告成功。
- [x] Git 同时保留两个输出流的诊断，冲突伴随错误时返回 `incomplete`。
- [x] 显式预演执行失败或清理失败时保留分组结果，区分前置拒绝和执行中断。
- [x] 无法确认新拒绝文件时保留拒绝路径，不回退到历史 `.svnpatch.rej`。

## 本轮复审核验

- 受影响路径的版本类型、删除范围、文本保护、缺失文件和改空授权见 [SVN 合并回归](../tests/test_svn_merge_safety.py)。
- 保留文件恢复、预演与正式冲突、异常证据保留、Windows 长路径清理使用独立临时工作副本验证。恢复失败时检查 `reason` 指向的同目录副本。
- 评测命令识别区分项目目录名、原生 `svn merge` 和 `--dry-run`，见 [评测工具测试](../evals/test_run.py)。

## 本阶段的支持边界

| 场景 | 处理方式 |
| --- | --- |
| 普通 UTF-8 文本增删改（含空文件）、目录型 External | 支持双向传递，按主树及 External 核对来源和路径 |
| 目标有无关修改 | SVN 目标允许并保留已有修改，Git 目标要求干净 |
| SVN 目标有同文件修改 | 通过必要的数据保护检查后交由原生工具处理，如实报告冲突、拒绝和跳过 |
| 相关路径已有未解决冲突 | 在正式应用前拒绝 |
| 二进制或非 UTF-8 内容变更、文件属性、权限、链接、复杂目录结构变换 | 拒绝传递 |
| 重命名和移动 | 可表示为普通文件删除与新增时按内容传递，不保留移动历史，保留目标端本地移动保护 |
| 自动解决冲突、自动回滚 | 不提供 |
| 跨 External 事务原子性、重复应用的幂等性、精确预测 Git 三方合并结果 | 不保证 |

---

## 核心原则：差异传递原则（Delta Transfer Principle）

> **顶层约束**：原生优先，编排而非仿真，显式优于隐式，数据安全优于便利，如实报告而非过度归因。
>
> **核心定位**：`svnwt` 是 SVN + Git 多工作空间管理与差异传递工具，而不是跨 VCS 的语义兼容层。
> - 内部设施严格治理（`.svnwt/` 由工具独占维护，不向用户暴露内部 `.git` 操作）；
> - 外部空间充分自治（`svn` 主工作副本与各 Git worktree 保持独立开发、测试、备份、冲突解决与提交自主权）；
> - 跨空间差异准确传递（负责提取差异、映射路径、调用原生 VCS、如实报告结果；不追求统一 SVN 与 Git 的冲突表现）。

### 已收敛并落地的架构决策

| 能力 | 最终契约 |
| --- | --- |
| `worktree -> svn`（`merge <wt> svn`） | 要求 `W == R` 及本机 `svnadmin`；Foreign-Repository `svn merge`（固定 `payload/` 根一次性临时仓、用完即删、零 `svn:mergeinfo`）+ 前置 `unversioned` 编排（未受控父目录自动 `A`、未受控 `Add vs Add` 局部 `--no-auto-props` 预版本化转原生 `C`）+ 常规模式结构冲突整批前置拒绝（`warnings`）+ `--force` 显式放行结构动作（普通文本冲突保持原生 `C`，退出码 `3`） |
| `svn -> worktree`（`merge svn <wt>`） | 要求 `W == R`、目标 worktree 干净、局部核验受影响路径 `BASE == R`；临时索引构提交 + 原生 `git cherry-pick --no-commit`（Git 原生登记 `UU`/`AA`/`modify_delete` 冲突，退出码 `3`） |
| `create --from-svn` | `svnwt create <name> [--sync] [--from-svn [--path ...]]`：前置校验非空与局部 `BASE == R` 后建仓并直接迁入选定 SVN 改动 |
| `worktree -> worktree` | `svnwt merge` 显式拒绝（`status: "rejected"`，退出码 `1`）；各 worktree 共享 `.svnwt/repo` 与本地 `svnwt/<name>` 分支，直接使用原生 Git（`git merge svnwt/<source>`、`git cherry-pick`）或 `svnwt diff <source>` |
| `--dry-run` | SVN 侧按计划拆分预演仓并调用原生 `svn merge --dry-run`（预测冲突返回 `conflicted`、退出码 `3`，零写入）；Git 侧返回只读执行计划与必要检查（`planned`，零对象库/索引写入，不建预演沙箱） |
| 忽略规则 | 仅保留显式 `svnwt ignore list / add / remove`（持久化于 `.svnwt/state.json`，托管渲染 `.git/info/exclude`） |
| `update` 闭环 | 保留 `svnwt update <name> --continue / --abort` |
| 结果语义 | 双端统一为 `applied` / `conflicted`（退出码 `3`） / `rejected` / `incomplete`（及 Git 预演 `planned`），移除旧补丁字段 `rejected`/`reject_files`/`skipped`，增加 `force`/`forced`/`warnings` |
| 明确不实现 | `worktree -> worktree` 的 `svnwt merge` 转发、树冲突临时仓暂留与惰性 GC（通过预版本化与结构冲突前置拦截消除树冲突）、`svn:ignore` 自动翻译、`remove --clean-ignored`、自动回滚与冲突解决命令 |

### 已明确接受的原生边界

- `worktree -> svn` 延迟要求本机可用 `svnadmin` 构造一次性微型临时仓（仅含受影响文件，用完即删，零 `svn:mergeinfo`）。
- Git 侧 `--dry-run` 仅返回只读前置检查计划（`planned`），不预测三方合并冲突；SVN 侧 `--dry-run` 在零写入前提下预测原生文本冲突与结构告警。

---

## 冻结范围之外的备选方向

本阶段不扩展二进制、非 UTF-8 编码、SVN 属性、权限或重命名元数据支持。面向多模型 Coding Agent 的扩展评测留待后续评估。
