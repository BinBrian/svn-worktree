# 子系统：并发与异常处理

涉及模块：`src/svnwt/project.py`、`src/svnwt/patch.py`、`src/svnwt/cli.py`。

## OS 内核锁模型

锁文件统一存放在 `.svnwt/locks/`，使用操作系统内核级文件锁（Windows `msvcrt.locking` / POSIX `fcntl.flock`），默认等待超时 `30s`（可通过环境变量 `SVNWT_LOCK_TIMEOUT` 调整）：

| 命令类别 | 加锁策略 | 并发特性 |
| --- | --- | --- |
| `status`、`diff`、`merge --dry-run` | 无锁 | 完全并行，不阻塞且不写任何状态或 Git index |
| `merge`（非 `--dry-run`） | 按工作区名排序依次获取 `source` 与 `target` 锁 | 独立空间并行，共享或链式 `merge` 自动排队串行且无死锁 |
| `init`、`sync`、`create`、`doctor` | 获取 `project.lock` | 项目级写操作串行；并发 `init` 拿锁后复检 `state.json`，同参幂等、异参拒绝 |
| `update`、`remove` | 固定顺序 `project.lock` → `wt-<name>.lock` | 避免与针对同一 worktree 的 `merge` 交错冲突 |

- 进程被强制终止时由操作系统内核自动释放文件锁，免除僵尸锁与手工删锁。
- 工具锁仅协调 `svnwt` 进程之间；运行写命令期间应暂停编辑器或原生 `git` / `svn` 命令对同一目标的并发写入。

## 原子落盘与中断恢复

- **单文件写入**：`atomic_write_bytes()` 使用同目录短前缀临时文件写入、`fsync` 后 `os.replace` 原子替换（Windows 下带短暂 `PermissionError` 重试），避免长文件名超限与半写入。
- **多文件写入前复核**：`patch.apply()` 在落盘前再次比对受影响目标文件与预检快照，防止预检后被外部修改覆盖。
- **中断上报与清理**：若多文件写入或分批 `svn delete` / `svn add` 途中中断，`stderr` 仅列出实际已触及的文件批次（不误报未执行的后续批次），并提示使用原生 `svn status` / `svn revert` 或 `git status` / `git restore` 在目标目录清理；`.svnwt/` 内部状态保持完好。
- **不完整初始化保护**：携带工作副本路径的并发 `init` 在获取项目锁后复查状态，避免将另一进程正在检出的仓库误判为初始化中断。如果锁内仍只有 `.svnwt/repo/` 而没有 `state.json`，则拒绝覆盖并提示保留现场供排查。参数和路径校验失败时不会创建 `.svnwt/`。
