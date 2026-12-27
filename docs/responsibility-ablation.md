# svnwt 工程职责消融审查

审查基准为 `964581dc54dba8081068b2a4fe92b718e05029ad`，状态格式为 `schema 4`。本文是对该版本的设计评审。现行行为以[架构设计](architecture.md)、[基线与开发线](subsystems/baseline-worktree.md)和[差异交换](subsystems/patch-exchange.md)为准。以下建议均未改变实现、数据格式或命令契约。

> svnwt 是一个基于 SVN 正式代码快照、利用 Git Worktree 扩展本地开发空间、通过原生版本管理工具实现显式差异传递的轻量编排工具。

[实测结果](#在临时仓库中观察到的边界) · [模块](#逐文件审查) · [命令](#命令与辅助功能) · [状态](#状态字段逐项审查) · [防护](#防御性检查逐组消融) · [测试成本](#测试维护成本与验证结果) · [实施顺序](#建议的消融顺序与停止条件)

## 结论与优先级

**最值得收缩的职责是替操作者改变目标空间的已有结构。** 普通文本三方合并需要可信前像、正确的工作副本和可核对的结果。删除障碍目录、恢复已删祖先、接管本地忽略文件则要求工具决定哪些目标端状态可以舍弃。两者现在集中在同一条 `merge` 路径上。

| 优先级 | 建议 | 预期收益与代价 |
| --- | --- | --- |
| **先防数据丢失** | `update` 在同步和合并前检查隐藏索引标志 | 分支已分叉时，合并失败仍可能丢失 `assume-unchanged` 隐藏的本地编辑。直接调用 Git 也复现了同一风险，见[实验 7](#7-更新失败后隐藏修改可能丢失) |
| 先纠正报告 | `status` 区分登记信息与当前事实。Git 迁入区分请求路径和实际暂存结果 | 防止操作者选错分支、误判对齐或把原生驱动返回成功理解为内容已传入。无需新增持久状态 |
| 首个职责消融实验 | 对会删除整棵目录或替换文件型祖先的操作，一律在写前给出障碍路径并整批拒绝。另测既有 `ignored` 文件的接管策略 | 让操作者先在目标端整理结构。代价是部分现有 `--force` 用例需要手工处理，属于支持范围变化 |
| 交回原生 Git | 优先评估 `update --continue / --abort` 的原生收尾路径 | 可省去对合并目标的专用分类、代为提交冲突解决结果和维护恢复提示。发起更新仍须保护用户数据 |
| 有迁移窗口再做 | 从名称推导登记 `path` 和创建时 `branch`。评估 `revision_fixed` 的展示价值 | 每条 worktree 登记少两个字符串。收益不足以单独推动一次状态迁移 |
| 维持现状 | 快照、来源清单、双向原生三方合并、选择与保护、执行证据、显式体检 | 删除这些职责会产生错误来源、漏传、误写、历史丢失或误报成功，均有跨工具的原因 |

判断时分别考察**撤掉整个能力**和**继续执行却撤掉检查**。例如，遇到目录障碍就拒绝会损失自动处理能力。仍然递归删除却省去嵌套仓库检查，可能丢失独立历史。可删代码量必须在前者落地并验证后重新计算。

## 在临时仓库中观察到的边界

以下实验复用 [tests/support.py](../tests/support.py) 建立的本地 SVN 仓、主工作副本、两个目录型 External 和 Git worktree。`R` 表示当前项目基线，`B` 表示 worktree 登记的 `base`，`W` 表示根据当前 `HEAD` 确认的有效基线。`W == R` 允许 worktree 拥有独立提交。

### 1. 登记事实可能掩盖当前分支和基线

从 `svnwt/a` 切到 `topic` 后，原生 Git 报告 `topic`，`svnwt status` 的 `branch` 仍是 `svnwt/a`。在 `topic` 上完成一次基线更新，再切回未更新的 `svnwt/a`，`status` 返回的 `base` 等于最新 `R`，工作区状态为空。对同一目录调用 `assert_aligned_baseline()` 却明确拒绝，原因是登记基线已不在当前历史中。

[cli.py L221–239](../src/svnwt/cli.py#L221-L239) 展开登记项，在 `effective_base()` 抛出任意项目 `Error` 时用 `B` 填回 `base`。这也会掩盖多重合并基点或清单损坏。**实际合并没有绕过校验**。风险在于用户和脚本会基于展示结果做决定。[官方操作指引](../skills/svnwt/SKILL.md#L28) 正要求读取此信息。

建议从 Git 查询当前分支并如实表示游离状态。有效基线无法确认时，明确标为未知并提供原因，保留登记值供诊断。切分支后也不能只凭 `svnwt/<name>` 推荐协作分支。不要用另一份持久化的“当前分支”修复这个问题。

### 2. 用户空间中的合并提交继承了工具身份

给临时仓配置 `Test Operator`，让 worktree 与新基线各有独立提交。`svnwt update a` 完成非快进合并后，作者与提交者均为 `svnwt <svnwt@localhost>`。[process.py L141–152](../src/svnwt/process.py#L141-L152) 也会覆盖 hooks 路径和提交签名配置。这些设置适用于内部自动提交，作用到 [update 和继续提交](../src/svnwt/project.py#L710-L766) 时，会改变保留在用户分支上的历史。快进更新没有这个新提交。

对照实验在 worktree 内直接用 Git 合入同一项目的基线提交。合并作者为配置的操作者，状态文件里的 `B` 仍旧，`effective_base()` 已识别 `W == R`，差异中仅有本地新增的 `topic.txt`。原生完成与中止冲突也有[回归覆盖](../tests/test_ignore_and_update.py#L123-L239)。这给出了退回原生收尾的可行路径。仍需保留对用户暂存区、忽略文件和进行中操作的保护。

### 3. 原生成功只证明 Git 接受了这次合并

给 `app.txt` 配置 `merge=localonly`，局部驱动 `merge.localonly.driver=true` 返回成功并保留本地版本。目标已有独立提交，SVN 传入内容与之不同。实际 `merge svn a` 返回 `applied` 且 `files` 含 `app.txt`，`git diff --cached --name-only` 为空，目标字节仍是本地版本。

[git_apply.py L291–311](../src/svnwt/git_apply.py#L291-L311) 检查了计划外暂存和冲突路径，允许实际暂存为请求集合的子集。这个放宽有必要，目标可能早已含有同一后像。建议沿用原生驱动，分别报告选中、实际暂存、冲突和无可见暂存变化的路径。对原先不同、事后仍无变化且无法核实的路径，明确说明证据不足。不能把空暂存区一律判失败，也不能声称已逐字传入。真实三方合并允许保留目标的独立修改。

同一实验中 `git check-attr` 显示 `text` 和 `eol` 为 `unset`，`merge` 仍是 `localonly`。共享 `info/attributes` 的字节保护确实影响用户 worktree。应明确这项共享约束，保留原生 `diff` / `merge` 自治，避免扩大覆盖面。

### 4. 一次差异传递可能改变目标文件的版本化状态

Git 新增 `copy.txt`，SVN 已有同内容 `?` 文件。预演为 `applied`、`forced=[]`，正式执行后该文件变为 `A`。换成 SVN 由 `svn:ignore` 忽略且内容不同的 `ignored.log`，预演预测 `add_add`，正式执行把 `I` 变成原生 `C`，同样无需 `--force`。两者均未向正式 SVN 仓提交。

[规划器](../src/svnwt/svn_merge.py#L757-L805) 把 `ignored` 和 `unversioned` 归入同类，[执行器](../src/svnwt/svn_merge.py#L1435-L1448) 会先 `svn add --no-ignore`。普通 `?` 同名新增的行为已有[明确契约和测试](../tests/test_svn_merge.py#L191-L273)。建议先让预演揭示将被纳管的文件和父目录。对已存在的忽略文件及忽略目录里的既有文件，优先试验拒绝并要求操作者先整理。保留向新目录交付普通新增文件、保留无关兄弟文件的能力。

### 5. 结构动作的影响范围可以大于源文件清单

源端新增文件 `foo`，目标为含 `extra.txt` 的目录 `foo/`。默认预演整批拒绝。`--dry-run --force` 返回 `applied`，`files` 只有 `foo`，`forced` 列出 `replace_dir_with_file` 及一个连带文件，预演后文件仍在。正式替换及文件型祖先被替换的行为由[现有隔离测试](../tests/test_svn_merge.py#L379-L490) 验证。

`--force` 是显式授权，当前实现也检查并报告影响。问题在授权粒度。一个开关涵盖选中文件、阻塞祖先和目录子树，目录明细最多展示五个样例。若目标是只传递明确选择的差异，优先取消跨层级写动作，保留障碍识别与零写入拒绝。

### 6. 单纯的修订号推进也会要求用户更新

只在 SVN 同仓的 `trunk` 之外新增目录，随后 `sync`。新旧 Git 树 ID 相同，基线提交 ID 不同，原 worktree 的对齐检查拒绝。[同步条件](../src/svnwt/project.py#L486-L510) 比较整个 `sources`，其中包括根修订号。这样能精确追溯每次记录的来源，也会把无代码变化的远端事件传递到用户分支。

建议单独评估“仅修订号变化”是否值得创建新基线。若选择复用旧快照，旧清单仍应描述当时真实采集的版本，不得覆盖历史清单或只比较 Git 树。相同字节可能来自不同 URL、UUID、External 拓扑或固定定义。保持 `W == R` 的校验可使这个实验局限于 `sync`。

### 7. 更新失败后隐藏修改可能丢失

**最高优先级，已复现未提交内容丢失。** [update L674–709](../src/svnwt/project.py#L674-L709) 用 `git status --porcelain` 判断干净，检查了未跟踪及可能被覆盖的忽略文件，却没有像 [Git 迁入](../src/svnwt/project.py#L630-L650) 或 [remove](../src/svnwt/project.py#L561-L588) 那样检查隐藏索引标志。`--ignored` 也看不到这种受控文件的隐藏编辑。

最小复现仅用于可丢弃的本地测试夹具。以 `tests/support.py` 的 `initialize()` 为起点，按下列顺序比较同文件和不同文件的结果。

1. 在 worktree `a` 新增并提交 `topic.txt`，让它与后续基线产生分叉。为受控的 `app.txt` 设置 `assume-unchanged`，再把其工作文件写成 `unrecorded local change`。确认 `ls-files -v` 显示 `h`，文件内容与索引不同，`status --porcelain` 为空。
2. 仅在临时 SVN 的 `seed` 修改并提交 `app.txt`，运行 `sync`。记录当前 worktree 的 `HEAD`、`base`、索引内容和工作文件字节。
3. 执行 `svnwt update a`。在 Windows、Git `2.45.1.windows.1` 上，原生 `ort` 报覆盖风险并中止，CLI 返回 1。`HEAD`、登记基线、索引中的文件内容和 `h` 标志均未变，磁盘内容却恢复为旧的 `first / second / third` 三行，隐藏编辑丢失。独立 worktree 上直接运行 `git merge --no-edit <R>` 也复现了这一结果。

| 对照情形 | 实测结果 |
| --- | --- |
| 同文件，分叉，`assume-unchanged` | 多次失败并丢失修改，CLI 和直接调用 Git 均复现 |
| 同文件，快进，`assume-unchanged` 或 `skip-worktree` | Git 拒绝，文件保留 |
| 同文件，分叉，`skip-worktree` | Git 拒绝，文件保留 |
| 不同文件，分叉，`assume-unchanged` | 更新成功，隐藏修改保留。此时迁入和移除检查仍会拒绝 |

**建议将这一项与精简工作分开修复。** 保留 `update` 时，在可选 `sync` 和 `git merge` 之前复用隐藏索引检查。临时实验把现有 `assert_clean_worktree()` 放在更新调用之前，快进与分叉分别搭配两种标志，四组均提前拒绝，未进入 `sync` 或 `merge`，文件、`HEAD` 和状态文件均不变。该实验没有修改生产代码。正式回归还应检查索引字节，确认未开启合并，也不自动解除用户标志。其他 Git 版本和平台仍待验证。

同一失败现场还出现了 `done ... Run update`。异常分支调用 [`stack.close()`](../src/svnwt/cli.py#L252-L257) 时没有把异常传给 [`phase`](../src/svnwt/project.py#L174-L184)，所以外层阶段按正常完成打印了提示。最终退出码仍为 1。简化进度时可先消除这一矛盾，保留失败原因。

## 逐文件审查

从该提交的 Git 对象统计物理行，含空行、注释和文档字符串。运行包 12 个文件共 **4,772 行**。`tests/` 含 72 行夹具，共 **5,164 行、144 个 `test_*` 方法**。原生工具、README、操作指引、CI 和独立的 `evals/` 不计入运行时代码。以下文件链接和行号均对应审查基准。

| 运行模块 | 行数 | 解决的问题与原生分工 | 保留边界与撤除代价 |
| --- | ---: | --- | --- |
| [`__init__.py`](../src/svnwt/__init__.py) | 1 | 向 CLI 提供版本号，另见 `pyproject.toml` | 发布便利。去掉常量需保证源码直跑也能取版本，不值得为一行引入安装依赖 |
| [`__main__.py`](../src/svnwt/__main__.py) | 3 | 把 `python -m svnwt` 接到同一入口 | 便利。移除会影响源码运行、测试和无启动器环境 |
| [cli.py](../src/svnwt/cli.py) | 384 | 命令、项目选择、锁顺序、分派、输出和退出码。Git/SVN 各自只报告单次命令 | 核心保留目标选择、锁与结果。收缩恢复命令拼接和重复提示。`status` 需纠正事实来源 |
| [config.py](../src/svnwt/config.py) | 188 | 校验项目根、相对布局、路径别名与冻结身份。单一 VCS 无法识别三类空间的边界 | 核心。去掉会使项目穿透、目录重叠或写入错误位置 |
| [files.py](../src/svnwt/files.py) | 298 | 原子写、路径集合、碰撞、文本与删除检查、Git 共享配置、临时文件操作 | 核心保留写保护和选择。`write_tree`、`clear_code` 仅为 SVN 导出补丁服务。共享忽略和属性应分开判断 |
| [process.py](../src/svnwt/process.py) | 241 | 隔离命令环境、捕获双流、转发进度、处理参数长度、批量读 blob | 核心保留命令隔离、原始字节、返回码和诊断。进度展示可瘦身。内部提交身份不宜自动覆盖用户历史 |
| [project.py](../src/svnwt/project.py) | 799 | 原生检出、更新、提交快照、worktree 管理之上，绑定状态、清单、锁和可恢复历史 | 核心保留内部治理及工作区归属。代办更新收尾、隐藏目录、规则管理各自可独立评估 |
| [svn.py](../src/svnwt/svn.py) | 506 | SVN 提供 XML、属性和 `BASE`。这里把主树与 External 投影到一棵目录树并核验 Git 前像 | 核心。仅靠 `svn diff` 或全局修订号无法核对局部归属和字节。固定版本标注可与发现分离 |
| [patch.py](../src/svnwt/patch.py) | 408 | 抽取净差异、过滤、校验路径、选择目标。另支持统一补丁导出与组合建仓 | 核心保留 `FileDelta` 提取和分派。两向 `merge` 都传 `include_patch=False`，导出格式可以独立调整 |
| [git_apply.py](../src/svnwt/git_apply.py) | 311 | 以 `R` 为父构造临时提交，交给 `cherry-pick --no-commit`，核对索引及冲突 | 核心。Git 可以做三方合并，但需要可信的 SVN 前后像和范围约束。单独的建仓前大小写检查随组合命令存在 |
| [svn_merge.py](../src/svnwt/svn_merge.py) | 1,490 | 为每个 SVN 工作副本构造原生合并输入，处理目标状态、预演、结构动作和结果核验 | 核心保留普通增删改、原生冲突、分组及核验。先限制结构写入，避免把正常传递与目标修复捆绑 |
| [transfer.py](../src/svnwt/transfer.py) | 143 | 汇总多命令与多工作副本的执行阶段、错误、冲突、清理失败和中断 | 核心。删去会混淆未开始、部分完成与冲突。无需持久事务、重放或自动回滚 |

### 最大模块的成本归属

`svn_merge.py` 占运行包 **31.2%**。按连续行区间拆分可避免把同一段代码算成多个独立的节省项。

| 行区间 | 行数 | 职责 | 消融判断 |
| --- | ---: | --- | --- |
| [1–180](../src/svnwt/svn_merge.py#L1-L180) | 180 | 数据结构、路径变换、大小写、语言与通知格式 | 共享。随结构动作收缩一部分计划字段 |
| [181–279](../src/svnwt/svn_merge.py#L181-L279) | 99 | 清单身份、最长归属、External 缺失与分组 | 必须保留。SVN 不知道文件在 Git 基线中的来源 |
| [280–590](../src/svnwt/svn_merge.py#L280-L590) | 311 | 稀疏节点、属性、冲突、类型和子树检查 | 日常写入的检查必须保留。永久拒绝目录替换后才可缩减子树普查 |
| [591–880](../src/svnwt/svn_merge.py#L591-L880) | 290 | 对每项选择原生合并、无操作、预版本化、拒绝或强制动作 | 混合。优先减少允许动作的种类，保留全组写前拒绝 |
| [881–983](../src/svnwt/svn_merge.py#L881-L983) | 103 | 显式添加、`payload/` 骨架、临时仓 r1 前像与 r2 后像 | 保留。去掉后失去现有原生合并输入，普通补丁不提供同等冲突登记契约 |
| [984–1069](../src/svnwt/svn_merge.py#L984-L1069) | 86 | 通知解析、预版本化辅助 | 结果核验共用。文件接管策略改变后再调整添加辅助 |
| [1070–1206](../src/svnwt/svn_merge.py#L1070-L1206) | 137 | 保留文件的独立备份和强制动作执行 | 条件性。保留恢复动作就必须保留备份及失败证据 |
| [1207–1325](../src/svnwt/svn_merge.py#L1207-L1325) | 119 | 对照通知、状态、属性、路径和磁盘字节 | 必须保留。防止漏传、错误归因及部分完成误报 |
| [1326–1362](../src/svnwt/svn_merge.py#L1326-L1362) | 37 | 隔离保留文件预演、计划预测、原生预演 | 普通预演保留。保留文件预演依赖恢复能力 |
| [1363–1490](../src/svnwt/svn_merge.py#L1363-L1490) | 128 | 全组准备、执行、停止、清理与异常汇报 | 保留整体顺序。删除写动作后同步减少执行分支 |

仅看目录障碍就涉及 `_probe_obstructing_dirs_info` 34 行、`_inspect_collateral` 18 行、`_validate_obstructing_dir_for_force` 57 行、`_directory_obstacle` 13 行，以及执行器 L1135–1151 的 17 行，共 **139 行**。其中包含默认拒绝、诊断和共享事实采集，不能整段删掉。相反，保留原生合并所需的 r1/r2 构造及其附近辅助只有上述 103 行。这个对比支持先审查结构处置权。

## 命令与辅助功能

下表成本按具名函数从 `def` 到末行计数，或明确列出代码区间。只列主要实现，分散的参数、错误消息、测试和指引需另计。**各列中的局部行数会相互重叠，不能相加当作净节省。**

| 命令或选项 | 解决的问题及原生替代 | 删除影响与建议 | 主要代码和状态成本 |
| --- | --- | --- | --- |
| `init [svn-path] [--worktrees]` | `svn info/checkout`、`git init` 不能共同约束项目布局及首次来源绑定 | 保留。重入轻检保障并发和半成品安全。自选容器主要是便利，已有项目依赖其路径 | `cli` L120–145，`Project.initialize` 24 行，配置与首次快照共用 |
| `sync` | `svn update` 提供正式代码，Git 提供快照。工具确保只更新内部副本及完整来源 | 保留。撤除会失去可信比较点。显式调用即可，无持续同步需求 | `Project.sync` 53 行，`check_repo` 14 行，每个新基线一份清单 |
| `create <name>` | `git worktree add` 执行创建，工具绑定基线、命名、路径和登记 | 保留。只调用 Git 会缺失项目登记与比较起点 | `validate_new_worktree` 11 行、`create` 11 行，每个名称一条登记 |
| `create/update --sync` | 相当于组合现有命令，额外约束先检查、再同步的顺序 | 便利。拆开后两次命令间可插入其他写入，失败时机也会变化。代码短，低优先级 | 三处同步分支各 2 行，另有 CLI 互斥与锁，无新字段 |
| `create --from-svn [--path]` | `create` 再 `merge svn <name>` 可覆盖成功路径 | 可选但有独立价值。拆分会失去空选区、错误来源、前像或大小写不符时不留新分支的保证。保留该保证就保留建仓前校验 | `create_from_svn` 35 行，`find_baseline_case_collision` 43 行，组合锁与失败输出。无额外持久字段 |
| `update <name>` | 原生 `git merge <R>` 能合入。工具另有受控引用、忽略文件碰撞、历史和状态检查 | 建议保留有保护的显式入口，先修实验 7。直接删除会丢失检查。是否产生用户分支合并提交、使用谁的身份需明确 | `update` 51 行、`_finish_baseline_update` 10 行，成功写 `base` |
| `update --continue / --abort` | 解决并暂存后可用原生 `git commit`，取消用 `git merge --abort`。`MERGE_HEAD` 可确定目标，不能证明发起者 | 优先交回 Git。损失引导、结构化返回与即时持久化 `base`。保留 `effective_base` 识别原生完成及拒绝歧义。原生命令不受 svnwt 锁协调 | `_verify_baseline_merge` 27 行，两个入口 13 + 11 行，提示前缀和转义 15 行。没有 `pending_update` |
| `remove` | `git worktree remove` 执行移除。工具检查登记、隐藏编辑、忽略文件、嵌套仓库和历史可达性风险 | 保留受保护的入口。仅删包装会留下登记问题和更弱的删除保护。传递成功不证明分支已合并 | `remove` 28 行，复用双向归属及删除遍历。删除登记，保留分支 |
| `status` | 原生两端可列脏文件，工具能关联多个空间、容器和基线 | 保留薄汇总，修正实验 1。原生状态文本可由用户继续查询。不能把工作区干净解释为没有累计差异 | `cli` L221–239 共 19 行，`dirty_paths` 10 行，只读 |
| `doctor` | `git fsck` 校验对象，SVN 查询身份，工具核对二者之间的登记与历史清单 | 保留显式诊断。移除主要影响发现损坏，不能把完整历史遍历转移到日常命令 | `doctor` 20 行，复用清单和归属检查。完整模式成本随基线历史和工作区数增长 |
| `ignore list / add / remove` | Git 原生 `info/exclude` 可共享规则，但该文件归工具独占且 `sync` 重渲染 | 规则编辑属便利。保留共享规则契约时保留入口，不能改为让用户手改内部文件。可共用增删持久化流程 | 四个操作与持久化函数共 39 行，列表和模式校验 20 行，渲染 13 行。规则列表与托管文件两处表示 |
| `diff` | `git diff` 和 `svn diff` 可分端查看。统一导出还承诺净差异、路径范围、文本及空文件语义 | 只读审查有价值。统一 Git 补丁格式可单独取舍，撤掉格式不影响两个 `merge`，会破坏导出消费者 | `patch` L216–327 的五个解析校验函数共 104 行，导出入口与构造 29 行，`files` 辅助 13 行。SVN 导出使用临时 Git 仓 |
| `diff --base` | Git 可显式比较某一提交，工具复用相同范围与导出保护 | 便利。保留成本低，历史偏离时仍能只读核对。禁止用于绕过写入对齐 | `patch` L64–76 共享选择逻辑，零持久状态 |
| `merge` 与 `--path` | 原生工具负责各自的合并，工具确定前后像、工作副本归属与选区 | 双向传递核心。移除选区会迫使整批迁入或手工拼装。继续拒绝 worktree 间代办合并 | `patch` L330–371 加两端适配器，执行期记录分组 |
| `merge --dry-run` | Git 只做只读前检。SVN 原生预演加部分计划推断 | 保留。撤除不直接改变正式字节，却失去写前核对。无须新建 Git 沙箱预测冲突。SVN 预测与实际通知要区分 | `git_apply` L276–278，`svn_merge` L1326–1362 和共享计划，SVN 按需建临时仓 |
| `merge --force` | 授权已检查的结构动作。原生 `svn add/delete/revert` 和文件整理可由操作者分步执行 | 首选限制跨层级删除和替换。若完全取消，原受保护场景必须保持拒绝，含清空非空文件。普通文本冲突继续交给 SVN | `ForcedAction` 9 字段，执行器 102 行，保留文件保护 30 行、隔离预演准备 9 行，另有规划和清理 |
| `-C / --project`、向上发现、帮助和版本 | 从子目录确定唯一项目，源代码和安装入口均可诊断 | 保留明确边界。自动发现与帮助是便利，错误项目回退会损害正确性 | `config` L155–165、`cli` L41–51、113–117、148–154，零持久状态 |

## 状态字段逐项审查

### 持久状态

[项目状态](../src/svnwt/project.py#L434-L457)保存配置和登记，[来源清单](../src/svnwt/svn.py#L250-L267)按内部基线提交保存。在有 `N` 个登记、`K` 个快照、第 `i` 个快照有 `Eᵢ` 个 External 时，登记有 `3N` 个叶字段，清单有 `Σ(1 + Eᵢ)` 条来源。用户分支提交数不增加清单数。已有数据的直接删键会触发 [schema 和登记校验](../src/svnwt/project.py#L40-L64)或[清单校验](../src/svnwt/project.py#L379-L421)。

| 位置和字段 | 事实来源与用途 | 撤掉后的影响与判断 | 维护单位 |
| --- | --- | --- | --- |
| `state.schema` | 指明解释规则，原生工具没有此信息 | 保留。不能安全识别未知格式时应停止 | 每项目 1 个整数及读取检查 |
| `svn.path` | 操作者选定的正式工作副本。相同 URL 可有多个副本 | 保留。SVN 能查身份，无法替用户选目标目录 | 每项目 1 条相对路径 |
| `svn.url` | 冻结绑定的分支路径，供远端查询和工作副本身份比对 | 保留。重新向当前 WC 取值会默认跟随 `switch` | 每项目 1 个字符串 |
| `svn.repository_uuid` | 冻结仓库身份，补足仅看 URL 的不足 | 保留。单独依赖 URL 不能识别原地更换仓库 | 每项目 1 个字符串 |
| `worktrees_dir` | 名称如何解析到用户选择的容器 | 保留。仅默认布局可省，空项目也需知道下次创建位置 | 每项目 1 条相对路径 |
| `baseline` | 已登记的快照 `R`，与内部 `main` 的 HEAD 交叉核对 | 保留。只读 Git 引用会把提交后、登记前的中断当作已完成 | 每项目 1 个提交 ID，每次新快照更新 |
| `ignores` | 用户显式规则的有序来源。Git 只消费渲染结果 | 条件保留。删除须先解决历史规则、`sync` 重渲染和 `doctor` 一致性。核心 `.svn/` 排除独立存在 | 每项目 1 个列表，另有 1 份共享渲染，写失败要恢复 |
| `worktrees` 的名称键 | 指明工具管理集合和锁名。`git worktree list` 还可能含用户自行创建的目录 | 保留。原生注册不能替代项目选择，不能自动接管所有工作区 | 每工作区 1 个键 |
| `worktrees[name].path` | 必须严格等于 `worktrees_dir/name` | 可推导。移除存储后仍须 `contained`、双向注册检查并继续输出路径 | 每登记少 1 个字符串，关联 L58–59、535、557 和状态输出 |
| `worktrees[name].branch` | 必须等于 `svnwt/name`，仅表示创建时的命名 | 可推导。删除持久字段不影响定位当前 Git 分支，仍需区分初始分支与实际分支 | 每登记少 1 个字符串，关联 L60–61、555–557 和状态输出 |
| `worktrees[name].base` | 记录历史下界 `B`，供 `effective_base`、更新、继续、取消和体检使用 | 保留。仅算 `merge-base HEAD R` 会把回到旧分支误当作合理的旧基线，丢掉偏离判断。若调整此策略，须单独决定允许哪些历史 | 每登记 1 个提交 ID，更新成功持久化，原生完成可先只读识别 |
| `git_commit` | 让清单内容和文件名互相校验 | 有意冗余。保留可发现清单错放，无法证明内容未被篡改 | 每快照 1 个提交 ID，一次等值检查 |
| `sources` 与 `sources[].path` | `.` 表示主树，其他项标识 External 的挂载位置，最长前缀决定归属 | 保留。去掉就无法按旧快照核对今天的拓扑，同仓多挂载也无法区分 | 每快照 1 个非空数组，每来源 1 个唯一根路径 |
| `sources[].url` | 当次检出的实际分支 URL | 保留。当前 `svn info` 不能还原历史快照的来源分支 | 每来源 1 个字符串 |
| `sources[].repository_uuid` | 当次检出的仓库身份 | 保留。与 URL 配对防止同路径不同仓库误投 | 每来源 1 个字符串 |
| `sources[].revision` | 每份工作副本实际采集的版本，记录浮动及固定来源 | 保留追溯。传递按局部字节和身份核对，不要求所有 WC 同版本。是否单凭它推进 `R` 见实验 6 | 每来源 1 个整数，参与整份清单比较 |
| `external.definition` | 当时生效的 External 定义原文，说明挂载和固定方式 | 建议保留追溯。删除不直接破坏按路径投递，但会改变同树不同定义的快照判定 | 每 External 1 行原文 |
| `external.revision_fixed` | 从 `-r` 和 peg 语法推断的标记，实际检出由 SVN 处理 | 可候选推导。传递不读此布尔值，校验、清单比较及测试依赖它。仍须解析出挂载路径，不能顺带删发现逻辑 | 每 External 1 个布尔值，`_has_fixed_peg` 7 行及混合解析分支 |

若未来采用推导字段，保留已有 CLI 输出的必要信息，单独验证迁移前后引用、工作区归属、基线和历史清单。不要为这次审查改写现有 `.svnwt`，也无需增加旧格式兼容分支。

### 单次调用中的状态

[transfer.py](../src/svnwt/transfer.py) 的四个数据类共 25 个字段，[SVN 计划](../src/svnwt/svn_merge.py#L35-L108)加上 [`_FileTarget`](../src/svnwt/svn_merge.py#L591-L607) 共 40 个字段。下面按用途列出各字段。临时计划与实际证据有不同生命周期，不能合并为一个“成功”布尔值。

| 载体 | 字段及必要性 | 可减部分与代价 |
| --- | --- | --- |
| `FileDelta` | `path` 定位，`before/after` 给出增删改与三方前像。`None` 表示不存在，`b""` 是真实空文件 | 保留全部 3 项。把缺失与空文件合并会改变删除和清空的授权 |
| `ExtractedDelta` | `deltas` 共享变化，`owners` 保存 SVN 实际归属，`manifest_commit` 指向 Git 来源清单，`raw_patch` 仅供导出 | `source` 在包内构造后没有读取者，候选去掉这 1 个字段。`Transfer.source` 仍用于 JSON。取消统一导出才考虑移除 `raw_patch` |
| `Transfer` | `source/target/dry_run/force/files` 描述请求，`groups/current/execution_started` 确定执行位置，`interrupted/errors/warnings` 支持退出码与诊断 | 保留。`execution_started` 还覆盖显式预演准备。`write_started` 是计算属性。顶层 `conflicts/forced/reason/status` 从组和错误派生，无需落盘 |
| `GroupResult` | `path/files` 记录分组范围，`status/conflicts/forced/reason` 记录事实或预演计划 | 单个原生返回码无法说明多组结果。未开始用 `not_run`，正式 `forced` 只收已完成动作。撤销强制能力后再改相应输出 |
| `_WcGroupInput` | `wc_rel/wc_path` 连接项目与本地坐标，`status_map/ci_map` 供状态查询，`local_deltas/external_rels` 供归属与子树保护 | 共 6 项。大小写索引按平台启用，子 External 集合主要服务目录删除。禁止整树操作后可缩小 |
| `_FileTarget` | `delta/path/item/content/unversioned/parents` 把文件及其目标状态传给决策分支 | 共 6 项。`unversioned` 目前合并 `?` 和 `I`，改变接管策略时须保留区别，不能仅按文件存在推断 |
| `PlannedDelta` | `delta/kind/target_bytes` 供执行后核验，`preversion_dirs` 服务纳管，`merge_r1/merge_r2` 明确原生前后像，`conflict_type/uses_dry_run_merge` 说明归类与预演方式 | 共 8 项。同名新增的合成前像可为空，不能始终等同于 `delta.before`。减少特殊动作才可能简化 |
| `SvnGroupPlan` | `wc_rel/wc_path/before_status/ci_map` 保留目标事实，`planned_deltas/forced_actions/warnings` 描述计划，`already_versioned_dirs/versioned_dirs_before_merge` 区分当前与预处理后的目录，`obstructed_dirs/obstructed_files` 限定允许的删除 | 共 11 项。优先消融最后两类障碍处置及相关集合，仍须核对意外删除 |
| `ForcedAction` | `path/local_rel/action/detail` 用于定位与报告，`delta/is_versioned/must_exist_on_disk/kept_bytes/preversion_dirs` 决定删除、恢复、备份和纳管方式 | 共 9 项。全部取消结构代办才可能整体消失。只禁递归删除时仍有保留文件恢复成本 |

执行期间还会有 OS 锁文件、SVN 临时仓及工作副本、Git 临时索引和对象。临时索引删除后，未挂到用户分支的 Git 对象仍可能留在共享对象库。`--keep-local` 的恢复副本在失败后可能留在目标文件旁。它们都不构成可重放的事务日志，也不应由常驻清理服务猜测恢复意图。

## 防御性检查逐组消融

表中给出代码区间和代表性测试入口。它们表示维护范围，包含共用实现。具体故障背景见[工程防护模式](defensive-patterns.md)和[并发与异常处理](subsystems/concurrency.md)。

| 受保护的动作 | 原生能力与仍需承担的检查 | 删除影响和建议 | 实现与回归位置 |
| --- | --- | --- | --- |
| 项目发现及初始化 | Git/SVN 只认识各自的根。遇到首个损坏的 `.svnwt` 即停，显式 `-C` 不回退，初始化锁内复核 | 保留。否则可能接管父项目、覆盖未完成的初始化 | `config` L44–57、155–165，`cli` L120–145，[配置测试](../tests/test_config_state.py#L45) |
| 目录布局及路径进入 | 检查绝对/相对路径、保留名、Windows 尾点和空格、解析后边界、短名、链接、Junction 和双向包含 | 保留。仅比较字符串或只做 `resolve` 都不能证明路径可安全写入 | `config` L12–37、60–136，[路径测试](../tests/test_baseline_sync.py#L21) |
| 状态与托管文件 | 校验 JSON 常量、格式、提交 ID、名称和托管路径，写入时临时文件同步后原子替换 | 保留。Git 索引锁不保护 JSON，单文件原子替换也不保证多个文件同时成功 | `project` L40–64、91–119，`files` L13–40、143–163，[非法登记](../tests/test_config_state.py#L128) |
| 并发写与只读查询 | 项目锁先于工作区锁，正式传递按名称排序。查询禁用 Git 可选锁 | 保留。原生锁不覆盖提取至核验全过程，移除会丢登记或交错执行。只读不等于跨命令一致快照 | `project` L122–171、209–226，`cli` L155–177，[并发](../tests/test_concurrency_cli.py#L74)、[索引](../tests/test_worktree_lifecycle.py#L330) |
| 内部快照纯度 | 对照 `main/HEAD`、状态、SVN 与 Git 干净性、远端和内部身份。强制暂存排除所有层级 `.svn`，再检查模式、嵌套 `.git` 和受控元数据 | 保留。单靠 ignore 不能保证强制暂存安全。不能将用户工作副本的未提交内容带进正式基线 | `project` L423–432、459–526，`svn` L232–267，[内部污染](../tests/test_baseline_sync.py#L264) |
| 归属与历史 | 比对 Git 顶层目录、common dir、私有元数据、回指和工作区列表，校验登记祖先、唯一有效基点及清单 | 保留。仅同属一个仓也可能错误指向兄弟索引。多重基点不可擅选 | `project` L280–334、590–628，[错连](../tests/test_git_3way_merge.py#L410)、[基线识别](../tests/test_worktree_lifecycle.py#L166) |
| 移除工作区 | 核对具名 HEAD、原生操作、worktree 锁、隐藏标志、忽略及未跟踪文件。遍历时不跟随链接，检查嵌套元数据，仅放行根部合法的 `.git` 文件 | 保留。原生状态列表可能看不到嵌套仓、游离历史或隐藏修改。禁止把忽略规则解释成删除授权 | `project` L561–588，`files` L75–102，[移除](../tests/test_ignore_and_update.py#L94)、[隐藏编辑](../tests/test_worktree_lifecycle.py#L281) |
| Git 操作、干净性与忽略碰撞 | 检查操作标志、未合并项、`ls-files -v`、索引、工作文件及忽略文件与入站路径的上下级冲突 | 保留。来源按选区，Git 迁入和移除按整个工作区，SVN 允许无关修改。`update` 缺口见实验 7。可收敛重复解析，保留各自范围 | `patch` L30–44、77–90，`project` L249–259、630–650、674–709，`files` L230–258，[忽略碰撞](../tests/test_worktree_lifecycle.py#L66) |
| 路径选择 | Git 用字面 pathspec，SVN 用 `matches/overlaps`。在读取文件内容前选择，检查祖先但不把祖先下的其他文件一起交付 | 保留。先读后筛会让无关二进制阻塞目标。裸前缀会误选 `SrcExtra`，大小写规则不一致会漏传 | `files` L197–227，`patch` L47–122，`svn` L270–346，[范围](../tests/test_transfer_reliability.py#L171) |
| 目标路径冲突 | 批内检查各层同名碰撞和文件目录互换，磁盘、Git 索引或树、SVN 状态及 External 前缀分别复核 | 保留。检查对象互不替代，磁盘缺失不代表索引无此路径。可共用前缀计算 | `patch` L185–213，`files` L261–298，`git_apply` L49–141，`svn_merge` L205–245，[目录别名](../tests/test_git_3way_merge.py#L487) |
| 文本与节点范围 | 原生可以传递更多种类。当前只接受普通 UTF-8 文本，区分空文件、二进制、权限、链接、子模块、复制、移动及目录元数据 | 保留受支持范围的拒绝规则。删检查会将有损映射伪装成完整交付。既有无关二进制不阻断 | `files` L166–184，`patch` L95–122，`git_apply` L162–209，`svn_merge` L579–588，[内容保护](../tests/test_svn_guards.py#L19) |
| SVN 根与 External 归属 | `wcroot-abspath`、URL、UUID、路径、缺失挂载、未登记嵌套 WC、受影响的 switched 节点。主树与目录型 External 分组 | 保留。SVN 看不到 Git 来源快照，错误分支的字节也可能相同。仅可共享身份比较，不应扩大为全局要求所有用户 WC 同版本 | `svn` L75–86、102–195、399–444，`svn_merge` L181–277，[双向身份](../tests/test_transfer_reliability.py#L131) |
| 两向前像 | 两向都核对 `W == R`。SVN 迁入还比较受影响文件 `BASE` 与 `R` 字节，新增查路径及祖先。迁回 SVN 用 Git 前像参与原生合并 | 保留不对称约束。放宽需要另立前像证明，反向照搬整树干净或同版本要求会损害自治 | `project` L652–661，`svn` L410–506，[对齐](../tests/test_git_3way_merge.py#L103) |
| SVN 目标状态 | `status --xml` 加 `info` 检查锁、已有冲突、移动、替换、类型、`D/!`、稀疏祖先和 `depth=exclude` | 保留。缺失可能是稀疏节点、目录或计划删除。不能直接恢复或覆盖 | `svn_merge` L280–438、544–576、757–805，[缺失目录](../tests/test_svn_merge_safety.py#L43)、[稀疏](../tests/test_svn_merge.py#L901) |
| SVN 属性 | 工作属性和 `BASE` 分别核验，检查本地属性状态及祖先冲突，`add` 禁用自动属性并复核 | 保留。仅查工作属性会漏掉删除最后一个属性或缺失节点。自动属性可改变交付字节 | `svn` L324–345，`svn_merge` L441–462、881–894、1295–1303，[属性](../tests/test_transfer_reliability.py#L210) |
| 结构冲突与整批前检 | 先检查所有分组，区分本地修改、缺失、已删无残留、改空和同名新增。`--force` 不传给 `svn merge` | 保留拒绝能力。撤销代办应把对应分支变成写前拒绝，不能退化为直接写文件或让前组先写 | `svn_merge` L630–878、1363–1419，[跨组拒绝](../tests/test_svn_merge_safety.py#L33) |
| 递归删除与保留文件 | 必须检查子树内链接、元数据、External、不可读节点、文本和属性。`revert` 可能覆盖保留内容，需备份、同步、原子恢复及复核 | 条件核心。撤销相应动作后才能缩减。保留动作时删掉检查会造成不可恢复损失 | `svn_merge` L465–541、1070–1204，[中断恢复](../tests/test_svn_merge_safety.py#L91)、[连带删除](../tests/test_svn_merge_safety.py#L287) |
| Git 提取和补丁覆盖 | 限制字节转换与外部 diff，批量读前像。导出时按 LF 识别路径、hunk 与空文件头 | 共享字节保护必须保留。覆盖校验只绑定导出，不能拿它证明 `merge` 成功，也不能声称它重建并核实了补丁每个字节 | `files` L155–163，`patch` L123–173、216–327，[属性和伪头](../tests/test_patch_exchange.py#L306) |
| Git 落点与核验 | 独立索引构造提交，关闭重命名重定向，检查暂存范围、冲突 stage、双流诊断和返回码 | 保留。目标重命名可能改写交付路径。还应报告实验 3 的无暂存变化 | `git_apply` L221–311，[重定向和额外写入](../tests/test_transfer_reliability.py#L30) |
| SVN 原生证据 | 核对 r1/r2、通知、跳过与冲突摘要，先保留冲突证据再读 XML，比较新增冲突、意外删除及后像 | 保留。单一退出码无法解释无通知、原有冲突和局部成功。避免扩展成第二套文本冲突求解器 | `svn_merge` L896–1044、1207–1323，[证据缺失](../tests/test_transfer_reliability.py#L235)、[通知不符](../tests/test_svn_merge_safety.py#L149) |
| 异常与中断 | 记录执行起点、已完成组、执行中组、未运行组、已完成的强制动作及清理或解锁失败 | 保留。误报 `rejected` 会诱导重复写入。`incomplete`、冲突明细与退出码 130 各自承载信息 | `transfer` L39–143，`cli` L252–281，`svn_merge` L1472–1490，[中断](../tests/test_transfer_reliability.py#L344) |
| 子进程和平台 | 区分双流完整捕获与长命令实时展示，隔离环境、处理 peg 参数、编码、长路径与只读临时文件 | 保留数据通道和环境隔离。阶段计时、恢复命令拼接可收缩。禁止把展示失败当成未执行。Windows SVN ASCII 限制属于支持策略 | `process` L23–241，`files` L105–128，[输出](../tests/test_process.py#L19)、[长路径](../tests/test_svn_merge_safety.py#L320) |

## 测试维护成本与验证结果

表中前两项数字取整个测试文件。最后一列是本轮实际运行的方法在审查基准中的起始行号。测试经常覆盖多个职责，文件名只说明主题。两个 SVN 合并专项文件共 1,412 行、32 个测试方法，占测试总行数的 27.3%。

| 文件 | 行数 | 方法数 | 本轮执行的方法起始行 |
| --- | ---: | ---: | --- |
| [test_baseline_sync.py](../tests/test_baseline_sync.py) | 431 | 16 | 135、382 |
| [test_concurrency_cli.py](../tests/test_concurrency_cli.py) | 318 | 8 | 144 |
| [test_config_state.py](../tests/test_config_state.py) | 291 | 5 | — |
| [test_git_3way_merge.py](../tests/test_git_3way_merge.py) | 624 | 12 | 536 |
| [test_ignore_and_update.py](../tests/test_ignore_and_update.py) | 307 | 5 | 123、241 |
| [test_patch_exchange.py](../tests/test_patch_exchange.py) | 470 | 17 | 375、408 |
| [test_process.py](../tests/test_process.py) | 271 | 14 | — |
| [test_svn_guards.py](../tests/test_svn_guards.py) | 195 | 6 | — |
| [test_svn_merge.py](../tests/test_svn_merge.py) | 1,080 | 13 | 191、379 |
| [test_svn_merge_safety.py](../tests/test_svn_merge_safety.py) | 332 | 19 | 33、91 |
| [test_transfer_reliability.py](../tests/test_transfer_reliability.py) | 404 | 19 | 30、65、131、344 |
| [test_worktree_lifecycle.py](../tests/test_worktree_lifecycle.py) | 369 | 10 | 166、281 |
| [support.py](../tests/support.py) | 72 | 0 | 夹具 |

**Windows 本地针对性回归 18/18 通过**，Python 3.12.14、Git 2.45.1.windows.1、SVN 和 svnadmin 1.15.0。未运行全套或跨平台矩阵。前述现场实验单独执行，未计入 18 例。通过的既有测试没有覆盖实验 7 的分叉更新丢失情形。

### 改一项功能需要复查多少测试

用 Python AST 遍历各 `test_*`，按完整字符串常量、函数或方法调用名以及值为 `True` 的关键字参数匹配。每行独立去重。方法篇幅按 `end_lineno - lineno + 1` 计算，包含其中的其他场景。**这是需要阅读的测试范围估计**，会漏掉帮助函数的间接调用，也会纳入选项拒绝和帮助文字断言。表中数字不能直接换算为删行数、覆盖率或工时。

| 职责和匹配条件 | 命中方法 | 方法篇幅 | 主要回归负担 |
| --- | ---: | ---: | --- |
| `--dry-run` 或 `dry_run=True` | 36 | 1,480 | 零写入、预测与计划、分组失败、退出码 |
| `--force` 或 `force=True` | 18 | 892 | 授权、拒绝、连带影响、已完成动作与清理 |
| `--keep-local` | 7 | 339 | 残留内容、恢复中断、精确预演。与上一行重叠 |
| `--from-svn` 或调用 `create_from_svn` | 4 | 163 | 无残留建仓前拒绝、部分完成、锁释放 |
| `--sync` 或 `sync=True` | 5 | 414 | 同步和检查先后、组合参数、并发推进 |
| `--continue` 或调用 `update_continue/update_abort` | 2 | 156 | 另有直接执行 Git 中止的用例。不能把所有 `--abort` 字符串计为 svnwt 收尾 |
| 调用 `effective_base` | 3 | 277 | 原生合入、清单损坏、多重基点及并发推进 |
| `--assume-unchanged` 或 `--skip-worktree` | 4 | 188 | 现有提取、迁入和移除保护，仍需增加更新回归 |
| `ignore` 或调用 `ignore_add/ignore_remove/ignore_list/validate_local_ignore_pattern/render_git_exclude_content` | 7 | 272 | 共享可见性、渲染失败、忽略文件保护 |
| 调用 `_verify_generated_patch/_validate_raw_patch/format_patch` | 3 | 163 | 文本补丁、属性干扰、伪造头与空文件 |
| `revision_fixed` | 2 | 68 | 浮动与固定 External 的来源记录 |
| 调用 `_hide_dir_on_windows` | 1 | 10 | 隐藏失败仅告警。另需查初始化的间接断言 |

## 建议的消融顺序与停止条件

1. **先封住已复现的损失路径。** 单独增加分叉、同文件、隐藏修改的回归。接入更新前置检查，保持来源端按路径过滤。同步、合并、解除标志均不得在拒绝路径启动。验证后再测 `status` 对实际分支与未知基线的报告，以及 Git 迁入无新增暂存的说明。
2. **只改内部实现的实验。** 共用 `ls-files -v -z` 解析，保留来源、迁入与删除的作用范围。移除包内未读取的 `ExtractedDelta.source` 前检查包外调用者。[`svn.statuses()`](../src/svnwt/svn.py#L227-L229) 在包内没有调用者，仓内仅见一个[测试使用点](../tests/test_patch_exchange.py#L62)，三行代码不值得单独破坏接口。Windows 隐藏目录函数 22 行、阶段计时 10 行、合并摘要 55 行主要改善体验，可随相关改动收敛。保留双流、退出码和失败证据。
3. **每轮只收缩一种目标端动作。** 首轮拒绝递归替换与祖先替换。验证主树和 External 全部零写入，原始障碍路径可见，普通文本增删改和原生冲突保持。下一轮单测接管忽略文件，再评估 `D/!` 恢复、`--keep-local` 和截断。只在确认对应写入不可达后撤除专属防护。保留拒绝类回归。
4. **原生收尾和组合命令分开评估。** 先验证用户原生完成、取消、同期 `sync` 推进、业务分支合并不被接管，再评估退出 `update --continue / --abort`。不能因为原生收尾可行就直接移除更新前保护。`create --from-svn` 以建仓前拒绝保证单独决策。
5. **最后处理持久状态。** 先证明推导值对所有合法登记等价，再决定是否值得迁移。迁移与命令收缩分批验证。任何用户可见行为变更都要同步双语 README、子系统文档、操作指引和对应评测。

每轮比较相同夹具中的文件字节、索引、引用、SVN 状态、清单、输出及退出码。普通支持路径出现漏传、误传、范围外改动、误报成功、证据丢失或代替用户作决定时，停止该轮精简。仅损失便捷步骤且原生路径经验证可用时，才具备收缩条件。
