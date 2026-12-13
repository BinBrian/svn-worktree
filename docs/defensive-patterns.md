# 工程防护模式（Defensive Patterns）

本文档记录 `svn-worktree` 在真实跨平台与集成测试中暴露并固化为长期不变量的缺陷类别及对应防护。新增防护规则应同时具备最小回归测试。

## 1. 跨平台路径别名与链接逃逸

- **缺陷类别**：
  - Windows 尾随 `.` 或空格（如 `checkout.`、`"checkout "`、`.svnwt.`、`...`）与 NTFS 8.3 短文件名在词法上与真实目录不同，但指向同一目录；
  - NTFS Junction 与 POSIX 符号链接可绕过简单字符串前缀检查，macOS APFS 默认大小写不敏感；
  - `worktrees` 的中间祖先已存在且为普通文件（如 `--worktrees file/x`）会导致 `init` 成功但后续 `create` 失败。
- **防护实现**（[config.py](../src/svnwt/config.py)）：
  - `contained()` 在 Windows 下拒绝尾随 `.` 或空格的路径分量，对 `_resolve_abs()` 展开后的路径复检项目边界与保留名（`.git` / `.svn` / `.svnwt`），并对未展开链接的原始逐段路径执行 `is_link()`（含 Windows `IO_REPARSE_TAG_MOUNT_POINT` 检测）。
  - `project_path()` 归一化项目内绝对路径时仅在项目根以下逐段检查链接，避免误杀 macOS `/var -> /private/var` 等系统祖先链接。
  - `workspace_paths()` 对规范化路径做双向包含检查，并结合 `os.path.samefile()` 覆盖已存在目录及其祖先的大小写/别名重叠，同时校验 `worktrees` 所有已存在祖先均为目录。

## 2. SVN 边界契约与来源身份

- **缺陷类别**：
  - URL 或本地路径包含 `@`（如 `v@beta`）时，SVN CLI 会把末段解析为 Peg Revision 而报错；
  - 仅检查 `(dir / ".svn").is_dir()` 会被受控子目录内残留的空 `.svn/` 欺骗，误将子目录当工作副本根目录接管；
  - 原生主工作副本执行 `svn switch` 或被替换为不同 UUID 仓库后，若不校验会导致差异合错分支或同步漂移。
- **防护实现**（[svn.py](../src/svnwt/svn.py)、[project.py](../src/svnwt/project.py)、[patch.py](../src/svnwt/patch.py)）：
  - 所有传给 SVN 的本地路径及远端 `svn info` URL 统一追加尾随 `@`（固定 revision 检出时追加 `@<rev>`）。
  - 通过 `svn_api.wc_root_info()` 复用原生 `svn info --xml` 的 `wc-info/wcroot-abspath`，并以 `os.path.samefile()` 验证目录本身即为工作副本根；保持 `svn_api.info()` 不含本地绝对路径，防止污染 `.svnwt/baselines/*.json`。
  - `state.json` 冻结绑定 `url` + `repository_uuid`；`sync`、`doctor` 及 `merge -> svn` 均校验双字段，绝不自动跟随 `svn switch`。
  - `_validate_sources()` 同时校验新采集和历史保存的清单。主树必须唯一且匹配冻结身份，每个 External 必须保留原始定义和固定版本标记。

## 3. Git 用户配置隔离与只读索引安全

- **缺陷类别**：
  - 用户全局 `~/.gitconfig` 或仓库配置中的 `diff.noprefix`、`diff.mnemonicPrefix`、`color.*`、`merge.ff=only`、`core.autocrlf`、`branch.*.mergeOptions`（`--no-commit`/`--squash`）及源码 `.gitattributes` 会破坏 Patch 格式、基线字节一致或合并语义；
  - 只读命令触发 Git 隐式刷新 `index`（stat-dirty 时）会修改 `.git/index` 并与并发写操作竞争。
- **防护实现**（[process.py](../src/svnwt/process.py)、[files.py](../src/svnwt/files.py)、[project.py](../src/svnwt/project.py)）：
  - `git()` 清除环境变量 `GIT_*`，强制注入固定 `-c` 配置并在 `update` 中显式传递 `--commit --no-squash --ff --no-edit --no-overwrite-ignore`；基线仓写入 `.git/info/attributes` 禁用过滤器与换行转换。
  - 只读命令统一传入 `no_optional_locks=True`（`git --no-optional-locks` + `GIT_OPTIONAL_LOCKS=0`）。

## 4. 隐藏脏状态与工作区数据保护

- **缺陷类别**：
  - `git status --porcelain` 看不到 `assume-unchanged` / `skip-worktree` 隐藏修改，直接 `remove` 会静默丢失本地改动；
  - 仅存在暂存区修改（工作文件与 `HEAD` 相同）或大小写变体忽略文件可能被 `apply` / `update` 覆盖；
  - 历史性空合并（`MERGE_HEAD` 存在但工作区干净）或游离 `HEAD` 上的提交易在 `update`/`remove` 中丢失。
- **防护实现**（[project.py](../src/svnwt/project.py)、[patch.py](../src/svnwt/patch.py)、[files.py](../src/svnwt/files.py)）：
  - `remove` 额外检查 `git ls-files -v -z` 非 `H ` 标记、具名分支 `symbolic-ref`、全量 `--ignored` 文件及进行中 Git 操作。
  - `update` 与 `apply` 使用大小写感知的 `find_path_conflict()` 检查忽略文件、暂存区与目标路径祖先/后代冲突，并在写前拒绝任何进行中的 Git 操作。

## 5. 项目发现与内部元数据完整性

- **缺陷类别**：
  - 子目录存在破损/未完成的 `.svnwt/` 时，若向上发现跳过它，会穿透并误操作祖先目录的另一个项目；
  - `state.json` 若为符号链接（含悬空软链），原子替换会断开链接造成双份状态分裂；
  - Python `json.loads` 默认接受 `NaN` / `Infinity` 非标准常量。
- **防护实现**（[config.py](../src/svnwt/config.py)、[project.py](../src/svnwt/project.py)、[cli.py](../src/svnwt/cli.py)）：
  - `Config.discover_root()` 遇到首个 `.svnwt` 即停（破损、普通文件或链接直接报错）；显式 `-C` / `--project` 绝不回退向上发现。
  - `state_path()` 在读写与存在性判断前拦截符号链接/Junction/非普通文件；JSON 解析统一传入 `parse_constant=_reject_json_constant`。
  - `_validate_state()` 在打开和重读项目时检查 worktree 名称、登记路径、创建分支和提交 ID。损坏的登记不能把操作重定向到主工作副本或其他 worktree。
  - `init` 在已有项目子目录或任意 SVN 工作副本内直接拒绝，所有前置校验在建锁前完成，失败不残留 `.svnwt/`。
