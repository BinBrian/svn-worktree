# 工程防护模式（Defensive Patterns）

本文档记录 `svn-worktree` 在真实跨平台与集成测试中暴露并固化为长期不变量的缺陷类别及对应防护。新增防护规则应同时具备最小回归测试。

## 1. 跨平台路径别名、目录大小写碰撞与链接逃逸

- **缺陷类别**：
  - Windows 尾随 `.` 或空格（如 `checkout.`、`"checkout "`、`.svnwt.`、`...`）与 NTFS 8.3 短文件名在词法上与真实目录不同，但指向同一目录；
  - NTFS Junction 与 POSIX 符号链接可绕过简单字符串前缀检查，macOS APFS 与 Windows 默认大小写不敏感；
  - 单次补丁中同目录层级出现大小写变体（如 `Folder/a.txt` 与 `folder/b.txt`）在大小写不敏感平台上会破坏路径归属；
  - `worktrees` 的中间祖先已存在且为普通文件（如 `--worktrees file/x`）会导致 `init` 成功但后续 `create` 失败。
- **防护实现**（[config.py](../src/svnwt/config.py)、[patch.py](../src/svnwt/patch.py)）：
  - `contained()` 在 Windows 下拒绝尾随 `.` 或空格的路径分量，对 `_resolve_abs()` 展开后的路径复检项目边界与保留名（`.git` / `.svn` / `.svnwt`），并对未展开链接的原始逐段路径执行 `is_link()`（含 Windows `IO_REPARSE_TAG_MOUNT_POINT` 检测）。
  - `project_path()` 归一化项目内绝对路径时仅在项目根以下逐段检查链接，避免误杀 macOS `/var -> /private/var` 等系统祖先链接。
  - `workspace_paths()` 对规范化路径做双向包含检查，并结合 `os.path.samefile()` 覆盖已存在目录及其祖先的大小写/别名重叠，同时校验 `worktrees` 所有已存在祖先均为目录。
  - `_validate_delta_paths()` 在大小写不敏感目标上同时校验**文件路径**与**每一级祖先目录前缀**的大小写碰撞，以及文件/目录同名互换。

## 2. SVN 边界契约、来源身份与 `svn patch` 数据安全

- **缺陷类别**：
  - URL 或本地路径包含 `@`（如 `v@beta`）时，SVN CLI 会把末段解析为 Peg Revision 而报错；
  - 仅检查 `(dir / ".svn").is_dir()` 会被受控子目录内残留的空 `.svn/` 欺骗，误将子目录当工作副本根目录接管；
  - 原生主工作副本或 External 执行 `svn switch`、被替换为不同 UUID 仓库、或 External 拓扑与基线清单不符时，若不校验会导致差异合错分支；
  - 目标 SVN 中已计划删除或替换（`D` / `R`）的祖先目录或目标文件本身若直接运行 `svn patch`，会将已删路径静默恢复为 `R` 或绕过原有文件属性保护；目标 SVN 存在未提交本地移动（`moved-to`/`moved-from`）时，`svn patch` 会沿移动关系改写目标文件并绕过原路径属性/二进制校验；大小写不敏感平台上 `status_map` 的大小写别名（如 `D Dir` 与 `dir/add.txt`）会绕过精确键查询；独立 CR（`\r`）换行会破坏 SVN 补丁语义；
  - `svn patch` 执行文件删除时可能静默删掉本地有未提交修改的版本化文件，或在删掉目录内最后一个文件时顺带删除该 SVN 目录；多 WC 合并若在首个 WC 写入后才准备后续补丁，会误报为未写入或中途失败；正式写入开始后若临时补丁目录清理抛出 `OSError`，若直接外抛会被 CLI 误归类为 `rejected` 并丢失已完成分组结果；
  - SVN 1.15 中 `svn patch` 遇 `rejected hunk` 或 `Skipped` 仍返回退出码 `0`，且 `.svnpatch.rej` 默认被 SVN 忽略不可见；`C`/`D` 通知若用 `\s+` 或 `.strip()` 解析会丢失文件名前导空格；简单前缀匹配还会将 `app.txt.bak.svnpatch.rej` 误归属给 `app.txt`。
- **防护实现**（[svn.py](../src/svnwt/svn.py)、[project.py](../src/svnwt/project.py)、[patch.py](../src/svnwt/patch.py)）：
  - 所有传给 SVN 的本地路径及远端 `svn info` URL 统一追加尾随 `@`（固定 revision 检出时追加 `@<rev>`）。
  - POSIX 下 `svn patch` 的删除预检、预演和正式应用均保留调用方的字符编码。只将消息语言设为英文，避免 `LC_ALL=C` 使中文文件名触发 `E000022`。Windows CI 使用 SlikSVN 1.14.5，保留重复拒绝时对新增编号 `.svnpatch.rej` 文件的核查。
  - 通过 `svn_api.wc_root_info()` 复用原生 `svn info --xml` 的 `wc-info/wcroot-abspath`，并以 `os.path.samefile()` 验证目录本身即为工作副本根。
  - `state.json` 冻结绑定 `url` + `repository_uuid`；`sync`、`doctor` 及 `merge -> svn` 校验主树与所有受影响 External 的身份与拓扑，拒绝已 `svn switch` 的子路径与未登记嵌套 `.svn`。
  - `status_map_from_doc()` 使用工作副本内的词法相对路径而非对条目调用 `resolve()`，避免未受控 Junction/软链将其 `unversioned` 状态覆盖到指向的真实受控目录并绕过删除前像保护。
  - `worktree -> svn` 在大小写不敏感目标上结合逐段缓存 `os.scandir`（覆盖干净受控目录）与 casefold 状态索引（覆盖已删目录）拒绝任意大小写别名碰撞，在单次祖先遍历中完成目标安全检查（`wc-locked`、`switched`、冲突、本地移动 `moved-to`/`moved-from`、无独立 CR 换行、祖先目录及目标文件本身无计划 `deleted`/`replaced`、无文件/目录类型障碍、无目标二进制/非 UTF-8 文件与 SVN 文件属性、拒绝空文件新增落到已有非空受控文件、删除目标版本化文件前像字节一致），随后完成全部分组补丁生成以及仅针对含删除分组的原生 `svn patch --dry-run` 空目录删除守卫，全部通过后再启动正式 `svn patch`；正式写入开始后的任意异常（含拒绝文件扫描、临时目录清理异常，以及对非 `rejected` 结果的锁释放异常）均保守标为 `incomplete` 并保留已确认的分组、文件、拒绝与跳过信息；解析原生 `C`/`A`/`R`/`D` 通知时按固定 10 列前缀保留前导空格，并通过每父目录 $O(1)$ 分桶缓存精确匹配 `.svnpatch.rej` / `.<digits>.svnpatch.rej`（排除同批实际新增的版本化文件），存在任何拒绝或跳过均标为 `incomplete` 并返回非 0 退出码。

## 3. Git 用户配置隔离、只读索引安全与子进程管道保护

- **缺陷类别**：
  - 用户全局 `~/.gitconfig` 或仓库配置中的 `diff.noprefix`、`diff.mnemonicPrefix`、`color.*`、`merge.ff=only`、`core.autocrlf`、`branch.*.mergeOptions`（`--no-commit`/`--squash`）及源码 `.gitattributes`（`binary`、`-diff`、`diff=<driver>`、`text`/`eol`、`filter`）会破坏 Patch 格式、基线字节一致、合并语义，或导致 `svn patch` 静默漏传文本改动；
  - 只读命令触发 Git 隐式刷新 `index` 会修改 `.git/index` 并与并发写操作竞争；
  - 子进程因配置错误或拒绝提前退出时向 stdin 写入大补丁可能触发 `BrokenPipeError` / `EINVAL`，且多线程转发输出在展示流损坏（如 broken stderr pipe）时容易丢输出或卡死管道，或在 CLI 摘要中重复重放原生 stderr。
- **防护实现**（[process.py](../src/svnwt/process.py)、[files.py](../src/svnwt/files.py)、[patch.py](../src/svnwt/patch.py)、[project.py](../src/svnwt/project.py)、[cli.py](../src/svnwt/cli.py)）：
  - `git()` 清除环境变量 `GIT_*`，强制注入固定 `-c` 配置（含 `core.commentChar=#`）并在 `update` 中显式传递 `--commit --no-squash --ff --no-edit --no-overwrite-ignore`；基线仓与补丁临时仓通过安全原子写将 `* -text -eol -filter -ident -working-tree-encoding` 写入 `.git/info/attributes`（不全局覆盖 `diff`/`merge`，避免破坏用户在 worktree 中的原生 `git diff`/`git merge` 行为）；提取与生成补丁统一传入 `--text --no-ext-diff --no-textconv`，按 `\n` 严格切分补丁行并通过 `_verify_generated_patch()` 校验全部预期路径与 hunk 覆盖，缺失即显式失败。
  - 只读命令统一传入 `no_optional_locks=True`（`git --no-optional-locks` + `GIT_OPTIONAL_LOCKS=0`）。
  - `run_capture()` 采用无线程 `subprocess.run()` 完整捕获 `stdout`/`stderr`（原生处理 stdin 提前关闭）并在完成后通过容错 `write_progress()` 转发输出，展示流为 `None`、已关闭（`ValueError`）或管道损坏（`OSError`）时绝不损坏捕获结果；CLI 将 `execute()` 与 stdout JSON 输出异常隔离，并在正式合并后的锁释放异常时仅将非 `rejected` 结果保守升级为 `incomplete` 并保留结果明细（绝不覆写前置零写入的 `rejected` 结果），避免执行完成后误报或二次崩溃；摘要不再重放已输出的原生 stderr，恢复与跳过路径提示在传入 `-C` 时保留转义 `-C`、使用 `--path=<arg>` 并在 Windows 采用 PowerShell 单引号字面量转义（覆盖 `$`、`@` 等特殊字符，防止 `$var` 展开、`--base @` 语法错误及 `-C @proj` 参数展开/splatting）。

## 4. 隐藏脏状态、嵌套版本库与写入结果归因

- **缺陷类别**：
  - `git status --porcelain` 与 `git diff-index` 看不到 `assume-unchanged` / `skip-worktree` 隐藏修改，导致 `remove` 静默丢失本地改动或 `diff`/`merge --path` 静默漏传修改；
  - 独立嵌套的 `.git` / `.svn` / `.svnwt` 仓库目录可能位于外层 Git 已跟踪目录内而不出现在未跟踪/忽略清单中，直接 `remove` 会永久删除嵌套仓库历史；
  - 历史性空合并（`MERGE_HEAD` 存在但工作区干净）、游离 `HEAD` 或用户自发 `git merge`（含 `git merge main`）易在 `update`/`remove` 中误操作；
  - 目标 Git worktree 受影响路径若存在二进制或非 UTF-8 已提交 blob 违反文本契约；正式 `git cherry-pick --no-commit` 启动后若靠 `git status --porcelain` 比较猜测未改动并误报为 `rejected`，会掩盖潜在副作用。
- **防护实现**（[files.py](../src/svnwt/files.py)、[project.py](../src/svnwt/project.py)、[patch.py](../src/svnwt/patch.py)）：
  - `remove` 在删除前检查双向 worktree 元数据归属、`git worktree lock`、`git ls-files -v -z` 非 `H ` 标记、具名分支 `symbolic-ref`、全量 `--ignored` 文件及进行中 Git 操作，并调用 `assert_no_nested_vcs()` 无跟随遍历整棵待删目录，拦截任何嵌套 `.git`/`.svn`/`.svnwt` 或不可读目录。
  - `extract_deltas()` 在调用 `git diff-index` 前即按选定路径检查 `git ls-files -v -z`，拦截来源端 `assume-unchanged` / `skip-worktree` 隐藏修改；`svn -> worktree` 先在 `_check_target()` 要求目标 worktree 合法注册、工作区完全干净（无进行中操作、无未合并项、无隐藏索引标记、无未提交/未跟踪改动）且已对齐当前本地基线（`W == R`），再通过 `verify_source_matches_baseline()` 局部核验受影响路径的 External 身份/拓扑及 SVN `BASE` 字节与当前基线 `R` 一致，随后在 `apply_to_worktree()` 检查受影响目标路径无磁盘/索引大小写碰撞、无目录/父路径障碍、无本地忽略文件冲突且目标已提交索引 blob 为有效 UTF-8 文本，正式应用通过一次性临时索引构造基于 `R` 的提交并调用原生 `git cherry-pick --no-commit`（绝不触碰 `.svnwt/repo` 工作树及主 `.git/index`），最后通过 `git ls-files -u -z` 阶段编号归类新增冲突。`create --from-svn` 在创建 worktree 前额外核验基线树大小写碰撞与非空匹配，前置失败绝不创建分支或目录。
  - `update` 遇冲突时保留原生 Git `MERGE_HEAD` 与 `MERGE_MSG`（不篡改 `MERGE_MSG`，也不在 `state.json` 保存易漂移的 `pending_update`）；`update --continue` / `--abort` 以原生 `MERGE_HEAD` 为唯一真相源，校验其为单提交、属于基线祖先链（`merge-base --is-ancestor`）、晚于记录 `base` 且具备有效清单，拒绝接管用户业务分支合并，`--continue` 使用 `--cleanup=strip` 并精准推进 `base` 到实际合入的基线提交。
  - 仅传 `merge.renames=false` 时，Git 仍可能将选中的旧路径改写到目标分支的新路径，甚至覆盖新目录下的本地忽略文件。传递时显式设置 `merge.renames=false`、`merge.directoryRenames=false` 及 `--strategy=recursive -Xno-renames`。写后按原始路径复核暂存与冲突范围，出现选区外路径时报告 `incomplete`。回归用例须同时检查忽略文件的内容及 `git reset --merge` 后的现场。
  - `merge` 从构造临时提交或执行正式 `svn patch` 开始记录写入，`create --from-svn` 从创建 worktree 开始记录。此后的任何非冲突失败、异常或临时目录清理失败一律保守归类为 `incomplete` 并保留已完成分组结果，不使用状态码启发式误报为 `rejected`。

## 5. 项目发现与内部元数据完整性

- **缺陷类别**：
  - 子目录存在破损/未完成的 `.svnwt/` 时，若向上发现跳过它，会穿透并误操作祖先目录的另一个项目；
  - `state.json` 或托管 `.git/info/exclude` 若为符号链接/Junction，原子替换会断开链接或写逃逸；
  - Python `json.loads` 默认接受 `NaN` / `Infinity` 非标准常量。
- **防护实现**（[config.py](../src/svnwt/config.py)、[project.py](../src/svnwt/project.py)、[cli.py](../src/svnwt/cli.py)）：
  - `Config.discover_root()` 遇到首个 `.svnwt` 即停（破损、普通文件或链接直接报错）；显式 `-C` / `--project` 绝不回退向上发现。
  - `state_path()`、`_managed_exclude_path()` 与 `configure_git()` 在读写前拦截符号链接/Junction/逃逸路径并统一复用 `atomic_write_bytes()` 原子落盘；忽略规则统一拒绝全部 ASCII 控制字符（`0x00`–`0x1f`、`0x7f`）；JSON 解析统一传入 `parse_constant=_reject_json_constant`。
  - `_validate_state()` 在打开和重读项目时校验 worktree 名称、登记路径、分支、提交 ID 与本地 `ignores` 列表；`init` 在已有项目子目录或任意 SVN 工作副本内直接拒绝，前置校验在建锁前完成，失败不残留 `.svnwt/`。

## 6. 差异选择与结果核查

- 路径筛选和安全检查共享 `PathSelection`。大小写折叠只用于匹配，传递保留原始拼写。用 `Src` 和 `SrcExtra` 验证目录边界，避免读取后再次按严格拼写过滤。
- SVN 以预期文件和通知核对覆盖情况。独立的拒绝片段、跳过、冲突统计或缺失通知均不能判定全部成功。未知数量保持未知。
- `svn -> worktree` 与 `create --from-svn` 局部核验受影响路径的 SVN `BASE` 与当前基线 `R` 字节一致、目标 worktree 干净且对齐 `R`。仅原生冲突返回 `conflicted`（识别并排除 `cherry-pick` 冲突预期行 `error: could not apply <commit>...`），同时存在其他执行错误时保留冲突并报告 `incomplete`。异常和中断沿用同一份分组记录。
- Git 来源在大小写不敏感时给 literal pathspec 加 `icase`，使隐藏状态检查和补丁范围一致。两个原生输出流均纳入错误判定。
- SVN 的工作属性列表可能因本地删除而为空。检查目标文件属性状态和祖先属性冲突，避免覆盖本地修改。删除范围在预检和正式输出中分别核对。历史拒绝文件不能作为本次拒绝的证据。

回归用例见 [test_transfer_reliability.py](../tests/test_transfer_reliability.py)。
