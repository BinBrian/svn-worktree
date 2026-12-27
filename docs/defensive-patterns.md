# 工程防护模式（Defensive Patterns）

本文档记录 `svn-worktree` 在真实跨平台与集成测试中暴露并固化为长期不变量的缺陷类别及对应防护。新增防护规则应同时具备最小回归测试。

## 1. 跨平台路径别名、目录大小写碰撞与链接逃逸

- **缺陷类别**：
  - Windows 尾随 `.` 或空格（如 `checkout.`、`"checkout "`、`.svnwt.`、`...`）与 NTFS 8.3 短文件名在词法上与真实目录不同，但指向同一目录；
  - NTFS Junction 与 POSIX 符号链接可绕过简单字符串前缀检查，macOS APFS 与 Windows 默认大小写不敏感；
  - 单次补丁中同目录层级出现大小写变体（如 `Folder/a.txt` 与 `folder/b.txt`）在大小写不敏感平台上会破坏路径归属；
  - `worktrees` 的中间祖先已存在且为普通文件（如 `--worktrees file/x`）会导致 `init` 成功但后续 `create` 失败。
- **防护实现**（[config.py](../src/svnwt/config.py)、[exchange.py](../src/svnwt/exchange.py)）：
  - `contained()` 在 Windows 下拒绝尾随 `.` 或空格的路径分量，对 `resolve_abs()` 展开后的路径复检项目边界与保留名（`.git` / `.svn` / `.svnwt`），并对未展开链接的原始逐段路径执行 `is_link()`（含 Windows `IO_REPARSE_TAG_MOUNT_POINT` 检测）。
  - `project_path()` 归一化项目内绝对路径时仅在项目根以下逐段检查链接，避免误杀 macOS `/var -> /private/var` 等系统祖先链接。
  - `workspace_paths()` 对规范化路径做双向包含检查，并结合 `os.path.samefile()` 覆盖已存在目录及其祖先的大小写/别名重叠，同时校验 `worktrees` 所有已存在祖先均为目录。
  - `_validate_delta_paths()` 在大小写不敏感目标上同时校验**文件路径**与**每一级祖先目录前缀**的大小写碰撞，以及文件/目录同名互换。

## 2. SVN 边界契约、来源身份与 Foreign-Repository `svn merge` 数据安全

- **缺陷类别**：
  - URL 或本地路径包含 `@`（如 `v@beta`）时，SVN CLI 会把末段解析为 Peg Revision 而报错；但 `svn checkout URL@ dest` 的本地目标目录不可追加 `@`，否则会创建字面名含 `@` 的目录；
  - 仅检查 `(dir / ".svn").is_dir()` 会被受控子目录内残留的空 `.svn/` 欺骗，误将子目录当工作副本根目录接管；
  - 原生主工作副本或 External 执行 `svn switch`、被替换为不同 UUID 仓库、或 External 拓扑与基线清单不符时，若不校验会导致差异合错分支；
  - 临时 SVN 仓在纯新增场景下若 `r1` 为空提交会触发 `E160006`；`svn merge --dry-run` 遇到尚未创建的新增目录会抛 `E155010` 并中断同组剩余文件的冲突预测；
  - 客户端 `auto-props` 与仓库继承型 `svn:auto-props` 会在普通 `svn add` 时自动注入 `svn:eol-style`/`svn:keywords` 等属性，破坏纯文本无属性契约；
  - 稀疏工作副本（`depth=exclude` 或祖先目录 `depth=empty`/`files`/`immediates`）在普通 `svn status --xml` 中不可见，易被误判为远端已删或目标不存在；
  - `svn delete --keep-local` 后重新编辑的文件若直接 `svn revert` 会覆写保留内容；已计划删除 `D` 或缺失 `!` 的文件直接调工作树 `svn proplist` 会失败，需通过 `proplist -r BASE` 防止 `--force` 绕过原有文件属性保护；
  - SVN 只报告 `? local/` 时，其下已有文件可能被忽略。先登记整个目录再判断会越过授权范围。递归删除同名目录还会误删选区外内容。
  - Windows 上临时 SVN 仓内的 `db/format` 等文件带只读位，直接 `shutil.rmtree` 会触发 `PermissionError`；
  - `svn merge` 通知行按固定 5 列前缀（4 状态列 + 1 空格）输出，若使用 `\s+` 或 `.strip()` 会丢失文件名前导空格。
- **防护实现**（[svn.py](../src/svnwt/svn.py)、[baseline.py](../src/svnwt/baseline.py)、[svn_plan.py](../src/svnwt/svn_plan.py)、[svn_merge.py](../src/svnwt/svn_merge.py)、[files.py](../src/svnwt/files.py)）：
  - 仅对支持 Peg Revision 的 SVN 参数追加尾随 `@`（固定 revision 检出追加 `@<rev>`），`svn checkout` 本地目录目标不追加 `@`。
  - POSIX 下 `svn merge` 预演和正式应用均保留调用方字符编码、仅将消息语言设为英文（避免 `LC_ALL=C` 使中文文件名触发 `E000022`）。
  - 通过 `svn_api.wc_root_info()` 复用原生 `svn info --xml` 的 `wc-info/wcroot-abspath`，并以 `os.path.samefile()` 验证目录本身即为工作副本根；`state.json` 冻结绑定 `url` + `repository_uuid`，校验主树与受影响 External 身份与拓扑。
  - `status_map_from_doc()` 使用工作副本内词法相对路径，避免未受控 Junction/软链将其 `unversioned` 状态覆盖到真实受控目录。
  - `worktree -> svn` 先按固定 `payload/` 根目录设计单一计划 `SvnGroupPlan`：前置完成磁盘/状态/External 前缀大小写别名检查、`svn info --xml` 稀疏工作副本检测（祖先 `depth != infinity` 及缺失目标 `depth=exclude`）、全量工作树属性及 `D`/`!` 路径 `-r BASE` 属性检查；全部 `svn add` 统一加 `--no-ignore --no-auto-props` 并复核零属性。
  - 全部工作副本先完成只读规划。`svn status --no-ignore --xml` 区分 `?` 与 `I`。对已知普通 `?` 文件要求 `--force`，拒绝忽略路径及未登记目录下状态不明的已有文件。新文件可以浅层登记必要父目录，禁止恢复受控父目录、替换文件型祖先或删除目录。
  - 正式执行前准备全部临时仓。复核授权文件类型，动作完成后才记入 `forced`。结合原生通知、前后 XML 与磁盘字节核验。临时仓在 `finally` 中清理，执行后异常保留已知结果。

### 删除范围、保留文件与核验失败

- SVN 的 `!` 可能代表整个目录。必须通过 `svn info --xml` 确认缺失目标是普通文件，且收到 `--force` 授权后，才能将其排入删除。
- SVN 更新后，本地修改的字节可能恰好等于 Git 删除前像。删除前同时核对 SVN 状态，遇到 `modified` 或 `added` 均视为本地改动。核验已有相同后像时仍须检查实际字节。
- 选中的已有文件及保留内容必须为普通 UTF-8 文本。遇到目录型障碍直接拒绝，避免展开选区外子树。
- `svn revert` 会覆盖保留文件。恢复前同步同目录备份并校验，原子回写成功且核对字节后再清理。预演保留文件的修改时在隔离工作副本里进行原生三方预演。
- 预演删除只接受删除通知。正式写入先保存原生冲突证据，状态查询失败仍保留路径，通知与 XML 不符时报告 `incomplete`。既有删除按组预先规范化，每个路径只查询自身和祖先，避免对每个删除项反复扫描全表。
- Windows 上临时仓 pristine 文件可能超过普通路径长度限制。递归清理使用扩展绝对路径，对只读普通文件仅重试删除，其余错误上报。
- 回归见 [test_svn_merge_safety.py](../tests/test_svn_merge_safety.py)。

## 3. Git 用户配置隔离、只读索引安全与子进程管道保护

- **缺陷类别**：
  - 用户全局 `~/.gitconfig` 或仓库配置中的 `diff.noprefix`、`diff.mnemonicPrefix`、`color.*`、`merge.ff=only`、`core.autocrlf`、`branch.*.mergeOptions`（`--no-commit`/`--squash`）及源码 `.gitattributes`（`binary`、`-diff`、`diff=<driver>`、`text`/`eol`、`filter`）会破坏 Patch 格式、基线字节一致、合并语义，或导致文本差异静默漏传；
  - 只读命令触发 Git 隐式刷新 `index` 会修改 `.git/index` 并与并发写操作竞争；
  - 子进程因配置错误或拒绝提前退出时向 stdin 写入大补丁可能触发 `BrokenPipeError` / `EINVAL`，且多线程转发输出在展示流损坏（如 broken stderr pipe）时容易丢输出或卡死管道，或在 CLI 摘要中重复重放原生 stderr。
- **防护实现**（[process.py](../src/svnwt/process.py)、[files.py](../src/svnwt/files.py)、[patch.py](../src/svnwt/patch.py)、[worktree.py](../src/svnwt/worktree.py)、[cli.py](../src/svnwt/cli.py)）：
  - 统一清除继承的 `GIT_*`，防止外部仓库或索引路径重定向。内部提交禁用钩子及签名并使用工具身份。工作区 `merge` 和 `--continue` 交给原生 Git 使用操作者的身份、钩子与签名。身份、钩子或签名失败时保留诊断，仅在存在未合并索引项时报告冲突。
  - `update` 显式传递 `--commit --no-squash --ff --no-edit --no-overwrite-ignore`。基线仓与补丁临时仓通过 `.git/info/attributes` 隔离文本转换，保留用户的 `diff`/`merge` 配置。补丁生成使用 `--text --no-ext-diff --no-textconv`，仅对非空导出执行一次完整覆盖核验。
  - 只读命令统一传入 `no_optional_locks=True`（`git --no-optional-locks` + `GIT_OPTIONAL_LOCKS=0`）。
  - `run_capture()` 采用无线程 `subprocess.run()` 完整捕获 `stdout`/`stderr`（原生处理 stdin 提前关闭）并在完成后通过容错 `write_progress()` 转发输出，展示流为 `None`、已关闭（`ValueError`）或管道损坏（`OSError`）时绝不损坏捕获结果；CLI 将 `execute()` 与 stdout JSON 输出异常隔离，并在正式合并后的锁释放异常时仅将非 `rejected` 结果保守升级为 `incomplete` 并保留结果明细（绝不覆写前置零写入的 `rejected` 结果），避免执行完成后误报或二次崩溃；摘要不再重放已输出的原生 stderr，恢复命令提示与 CLI 参数转义辅助在传入 `-C` 时保留转义 `-C`、对路径使用 `--path=<arg>` 并在 Windows 采用 PowerShell 单引号字面量转义（覆盖 `$`、`@` 等特殊字符，防止 `$var` 展开、`--base @` 语法错误及 `-C @proj` 参数展开/splatting）。

## 4. 隐藏脏状态、嵌套版本库与写入结果归因

- **缺陷类别**：
  - `git status --porcelain` 与 `git diff-index` 看不到 `assume-unchanged` / `skip-worktree` 隐藏修改，导致 `remove` 静默丢失本地改动或 `diff`/`merge --path` 静默漏传修改；
  - 独立嵌套的 `.git` / `.svn` / `.svnwt` 仓库目录可能位于外层 Git 已跟踪目录内而不出现在未跟踪/忽略清单中，直接 `remove` 会永久删除嵌套仓库历史；
  - 历史性空合并（`MERGE_HEAD` 存在但工作区干净）、游离 `HEAD` 或用户自发 `git merge`（含 `git merge main`）易在 `update`/`remove` 中误操作；
  - 目标 Git worktree 受影响路径若存在二进制或非 UTF-8 已提交 blob 违反文本契约；正式 `git cherry-pick --no-commit` 启动后若靠 `git status --porcelain` 比较猜测未改动并误报为 `rejected`，会掩盖潜在副作用。
- **防护实现**（[files.py](../src/svnwt/files.py)、[worktree.py](../src/svnwt/worktree.py)、[delta.py](../src/svnwt/delta.py)）：
  - `remove` 在删除前检查双向 worktree 元数据归属、`git worktree lock`、`git ls-files -v -z` 非 `H ` 标记、具名分支 `symbolic-ref`、全量 `--ignored` 文件及进行中 Git 操作，并调用 `assert_no_nested_vcs()` 无跟随遍历整棵待删目录，拦截任何嵌套 `.git`/`.svn`/`.svnwt` 或不可读目录。
  - `hidden_index_flags()` 按字面选区检查 Git 来源，迁入 Git、移除及普通 `update` 检查整个工作区。即使没有隐藏编辑，任意标志也足以拒绝更新。检查在 `--sync` 和合并之前完成。回归覆盖快进、分叉、有无隐藏编辑及上游同路径变更。
  - `exchange.py` 确认目标工作区归属、干净状态和基线对齐。`_verify_source()` 校验选中路径来源及 `BASE`，复用批量查询的模式。`git_apply.py` 检查大小写、路径类型、忽略文件和目标文本，使用临时索引和原生 cherry-pick。新建迁入在建树前检查选区非空、前像和大小写。
  - `update` 遇冲突时保留原生 Git `MERGE_HEAD` 与 `MERGE_MSG`（不篡改 `MERGE_MSG`，也不在 `state.json` 保存易漂移的 `pending_update`）；`update --continue` / `--abort` 以原生 `MERGE_HEAD` 为唯一真相源，校验其为单提交、属于基线祖先链（`merge-base --is-ancestor`）、晚于记录 `base` 且具备有效清单，拒绝接管用户业务分支合并，`--continue` 使用 `--cleanup=strip` 并精准推进 `base` 到实际合入的基线提交。
  - 仅传 `merge.renames=false` 时，Git 仍可能将选中的旧路径改写到目标分支的新路径，甚至覆盖新目录下的本地忽略文件。传递时显式设置 `merge.renames=false`、`merge.directoryRenames=false` 及 `--strategy=recursive -Xno-renames`。写后按原始路径复核暂存与冲突范围，出现选区外路径时报告 `incomplete`。回归用例须同时检查忽略文件的内容及 `git reset --merge` 后的现场。
  - `merge` 从构造临时提交或开始执行目标写入（登记已授权文件/文件级操作/正式 `svn merge`）起记录写入，`create --from-svn` 从创建 worktree 开始记录。此后的任何非冲突失败、异常或临时目录清理失败一律保守归类为 `incomplete` 并保留已完成分组结果，不使用状态码启发式误报为 `rejected`。

- `diff` 定位来源与选择比较点时传递同一份登记。若工作区在两步之间被移除，报告工作区不可用，避免直接索引已消失的登记。正式传递拿齐工作区锁后再查登记。对应 `test_concurrency_cli.py` 的移除与等锁测试。
- 迁入前置拒绝保留完整提取后已知的文件列表。清理和锁关闭错误与原有原因一同报告，避免覆盖已确认冲突或已完成分组。对应 `test_transfer_reliability.py` 的双入口拒绝与描述符关闭故障测试。
- `exchange` 在解锁和最后一条进度提示结束后才汇总传递结果。CLI 只在项目打开失败时请求构造前置拒绝，避免用空白记录覆盖已经写入的事实。`test_interrupt_during_final_progress_preserves_completed_transfers` 在完成提示处注入中断，同时核对 SVN 文件、Git 暂存内容与分组记录。

## 5. 项目发现与内部元数据完整性

- **缺陷类别**：
  - 子目录存在破损/未完成的 `.svnwt/` 时，若向上发现跳过它，会穿透并误操作祖先目录的另一个项目；
  - `state.json` 或托管 `.git/info/exclude` 若为符号链接/Junction，原子替换会断开链接或写逃逸；
  - Python `json.loads` 默认接受 `NaN` / `Infinity` 非标准常量。
- **防护实现**（[config.py](../src/svnwt/config.py)、[state.py](../src/svnwt/state.py)、[maintenance.py](../src/svnwt/maintenance.py)）：
  - `Config.discover_root()` 遇到首个 `.svnwt` 即停（破损、普通文件或链接直接报错）；显式 `-C` / `--project` 绝不回退向上发现。
  - `state_path()`、`managed_exclude_path()` 与 `configure_git()` 在读写前拦截符号链接/Junction/逃逸路径并统一复用 `atomic_write_bytes()` 原子落盘；忽略规则统一拒绝全部 ASCII 控制字符（`0x00`–`0x1f`、`0x7f`）；JSON 解析统一传入 `parse_constant=reject_json_constant`。
  - schema 5 在打开和重读时校验名称、精确字段、完整提交 ID 和忽略规则。按配置和名称推导的路径仍要检查 Git 双向关联。`status` 对推导失败的工作区返回 `base: null`，避免把登记值误报为已确认现状。`init` 在建锁前校验项目位置，在锁内重新核对状态。

## 6. 差异选择与结果核查

- 路径筛选和安全检查共享 `PathSelection`。大小写折叠只用于匹配，传递保留原始拼写。用 `Src` 和 `SrcExtra` 验证目录边界，避免读取后再次按严格拼写过滤。
- SVN 结合原生输出、前后 `svn status --xml` 与磁盘字节逐类核验成功证据。独立冲突统计、意外树/属性冲突、`Skipped` 或缺失证据均不能判定全部成功。既有无关冲突不归因于本次合并。
- `svn -> worktree` 与 `create --from-svn` 局部核验受影响路径的 SVN `BASE` 与当前基线 `R` 字节一致、目标 worktree 干净且对齐 `R`。仅原生冲突返回 `conflicted`（识别并排除 `cherry-pick` 冲突预期行 `error: could not apply <commit>...`），同时存在其他执行错误时保留冲突并报告 `incomplete`。异常和中断沿用同一份分组记录。
- Git 来源在大小写不敏感时给 literal pathspec 加 `icase`，使隐藏状态检查和补丁范围一致。两个原生输出流均纳入错误判定。
- 已删除或缺失的文件通过 `svn proplist -r BASE` 检查原有属性，现存受控文件检查工作属性。新增目录与文件禁用自动属性并复核。预演和正式执行均核对删除范围。

回归用例见 [test_transfer_reliability.py](../tests/test_transfer_reliability.py)。
