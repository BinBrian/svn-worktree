# 子系统：并发与异常处理

`locks.py` 提供操作系统锁。`baseline.py`、`worktree.py`、`maintenance.py` 和 `exchange.py` 的公开写入口负责按下表取锁，已持锁的步骤通过 `sync_locked`、`create_locked` 等复用。CLI 不重复取锁。传递入口在锁内通过 `Transfer.run_group` 记录执行事实。清理及释放锁后，`Transfer` 汇总结果。释放失败时保留原有原因、已完成的组与动作。

## OS 内核锁模型

锁文件统一存放在 `.svnwt/locks/`，使用操作系统内核级文件锁（Windows `msvcrt.locking` / POSIX `fcntl.flock`），默认等待超时 `30s`（可通过环境变量 `SVNWT_LOCK_TIMEOUT` 调整）：

| 命令类别 | 加锁策略 | 并发特性 |
| --- | --- | --- |
| `status`、`diff`、`ignore list`、`merge --dry-run` | 无锁 | 完全并行，不阻塞且不写工作区、Git 索引或对象库 |
| `merge`（非 `--dry-run`） | 按工作区名排序依次获取 `source` 与 `target` 锁 | 共享工作区时自动排队串行且无死锁（仅支持跨 SVN/Git 边界） |
| `init`、`sync`、`create`（不含 `--from-svn`）、`ignore add`、`ignore remove`、`doctor` | 获取 `project.lock` | 项目级写操作与体检串行；并发 `init` 拿锁后复检 `state.json`，同参幂等、异参拒绝 |
| `create --from-svn` | 固定顺序 `project.lock` → `svn.lock` | 前置抽取与 `BASE == R` 校验在建 worktree 前完成，避免与针对 `svn` 的 `merge` 竞争 |
| `update`、`remove` | 固定顺序 `project.lock` → `wt-<name>.lock` | 避免与针对同一 worktree 的 `merge` 交错冲突 |

- 进程被强制终止时由操作系统内核自动释放文件锁，免除僵尸锁与手工删锁。
- 锁顺序保持全局一致：`project.lock` 永远先于工作区锁（`svn.lock` / `wt-<name>.lock`），`merge` 按字典序获取双工作区锁且不申请 `project.lock`，杜绝死锁。
- 工具锁仅协调 `svnwt` 进程之间；运行写命令期间应暂停编辑器或原生 `git` / `svn` 命令对同一目标的并发写入。

打开项目与获得锁是两个读取时点。正式 `merge` 先核对方向和名称，按名称排序拿齐两端锁后读取一次登记，用于定位工作区与确认基线对齐。等待期间如果工作区已移除，拒绝操作。只读 `diff` 用同一份登记定位工作区并推导基点。现场目录和 Git 引用仍可能变化，无法继续读取时正常退出并报告原因。

## 原子落盘、只读预演与中断处理

- **内部元数据原子写入**：`atomic_write_bytes()` 使用同目录短前缀临时文件写入、`fsync` 后 `os.replace` 原子替换（Windows 下带短暂 `PermissionError` 重试），用于 `state.json`、`baselines/*.json` 与托管 `.git/info/exclude`。
- **只读 `--dry-run` 隔离**：
  - `worktree -> svn --dry-run` 在 `.svnwt/svnmerge-*` 按需创建临时 SVN 仓，能直接合并的项在目标上运行原生预演。保留文件的修改在隔离的 r1 工作副本中用原生预演核对。新目录、同名新增和直接结构动作按计划判断。不写目标 SVN 工作副本，结束时立即清理临时仓。
  - `svn -> worktree --dry-run` 仅做只读前置校验（含受影响路径 `BASE == R` 与目标 worktree 干净/对齐校验）并输出执行计划，不写目标工作区、不建临时索引、不触碰 `.svnwt/repo/.git/objects`。
- **部分执行与状态如实汇报**：
  - 显式 SVN 预演从开始准备预演仓或执行首个纯计划分组起，执行错误、中断和后续清理异常均保留已知分组结果并返回 `incomplete`。准备和清理同时失败时保留两个原因。正常预测出原生文本冲突时返回 `conflicted`（退出码 `3`，零目标写入）。常规模式下的结构性冲突告警在任何临时仓构造和写入前整批返回 `rejected`。
  - `transfer.py` 仅在进程内记录执行进度。正式应用期间捕获 Ctrl+C 时保留已完成组，将执行中和未启动的组分别标为 `incomplete` 与 `not_run`，输出可用 JSON 并退出 130。强制终止进程或输出流不可用时无法保证交付 JSON，不自动重试或回滚。
  - 多 External SVN 合并中，单组出现已确认的原生文本冲突 `C`（`conflicted`）不阻断后续独立分组继续执行；若某组执行返回非零、核验失败、出现意外树/属性冲突或抛异常，立即停止后续分组并将其标为 `not_run`，整次返回 `incomplete` 与退出码 `1`；
  - 一旦进入正式写入阶段，任何后续状态查询、属性复核、临时仓清理（`rmtree_readonly`）或子进程异常一律归类为 `incomplete`，并保留已确认的分组、文件、已知冲突与**仅已完成的 `forced` 动作**，严禁误报为未产生修改的 `rejected`；
  - 对 `--keep-local` 文件，执行恢复前在原件同目录落盘并核验独立副本。原子回写和内容核验完成后才移除该副本。恢复中断时检查 JSON 的 `reason` 和同目录的 `.svnwt-keep-*.bak`，保留原件和副本供人工核对。强制终止可能来不及输出 JSON。
  - 从 SVN 迁入时，`merge` 在开始构造临时提交前记录写入启动，因为对象库可能已在清理临时索引前发生变化。`create --from-svn` 从创建 worktree 开始记录，直到传递结束。
  - 正式 `merge` 或 `create --from-svn` 结束后的锁释放异常：仅将非 `rejected` 的正式合并结果（如 `applied` / `conflicted` / `incomplete`）保守升级为 `incomplete` 并保留结果明细，绝不覆写前置检查已拒绝、零写入的 `rejected` 结果；
  - 中断后 `.svnwt/` 内部基线与历史保持完好，目标工作区现场可直接使用原生 `svn status` / `git status` 核查与处理。
- **不完整初始化保护**：携带工作副本路径的并发 `init` 在获取项目锁后复查状态，避免将另一进程正在检出的仓库误判为初始化中断。如果锁内仍只有 `.svnwt/repo/` 而没有 `state.json`，则拒绝覆盖并提示保留现场供排查。参数和路径校验失败时不会创建 `.svnwt/`。
