# 子系统：差异交换

`delta.py` 共享差异提取逻辑和 `FileDelta`。`patch.py` 为 `diff` 选择比较点、导出并核验补丁。`exchange.py` 负责 `merge` 与 `create --from-svn` 的锁、方向授权和分派。`svn_plan.py` 只读构造计划，`svn_merge.py` 准备临时仓、执行合并并独立核验，`git_apply.py` 核验 SVN 来源并执行 Git 端检查与应用。`transfer.py` 管理本次执行结果，`cli.py` 负责输出和退出码。

## 命令一览

```sh
svnwt diff feature-a
svnwt diff svn
svnwt diff feature-a --base <commit>
svnwt merge feature-a svn --dry-run
svnwt merge feature-a svn --path src/module
svnwt merge feature-a svn --force
svnwt merge svn feature-a --dry-run
svnwt merge svn feature-a --path src/module
```

> **跨 VCS 边界与基线对齐约束**：`svnwt merge` 仅在 SVN 与 Git worktree 边界之间传递差异（`worktree -> svn` 与 `svn -> worktree`），且要求参与的 worktree 已对齐当前本地基线 `R`（落后时需先运行 `svnwt update <name>`）；`--base` 仅保留于只读 `svnwt diff`。直接执行 `svnwt merge <wt-a> <wt-b>` 不受支持且会显式拒绝（`status: "rejected"`，退出码 `1`）。所有 worktree 共享 `.svnwt/repo` 与本地 `svnwt/<name>` 分支，worktree 之间协作请在目标 worktree 内直接使用原生 Git（如 `git merge svnwt/<source>`、`git cherry-pick`），或通过 `svnwt diff <source>` 导出未提交/按路径过滤的净差异。

## 差异范围

| 来源及选项 | 差异范围 |
| --- | --- |
| `svn` | 原生 SVN 主工作副本（含目录型 External）的受控修改、已 `svn add` 新增与已 `svn delete` 删除 |
| worktree 默认 | 该 worktree 当前有效基线（自动识别已合入的合法基线提交）到当前工作文件的累计净差异（含暂存与未暂存；新文件须先 `git add`） |
| worktree `--base <commit>` | 仅用于只读 `svnwt diff`，显式指定 Git 比较起点，适用于自行变基/重置历史后重选参照 |
| `--path <relative-path>` | 相对于来源工作区的代码根目录，与当前目录无关。例如过滤 `worktrees/feature-a/src/module` 时传 `--path src/module`。可重复指定，在读取文件内容前生效 |

## 传递原则与目标端行为

`svnwt` 遵循**差异传递与差异解决分离**：`worktree -> svn` 允许原生 `svn` 存在未提交修改且不要求原生 `svn` 全局同版本；参与 `merge` 的 worktree 须已对齐最新本地基线 `R`（`W == R`），`svn -> worktree` 要求目标 worktree 工作区干净且受影响文件的 SVN `BASE` 与 `R` 一致，分别调用目标 VCS 原生能力并如实报告结果。

### 1. 通用提取与前置数据安全检查

- SVN 使用同一套大小写及目录边界规则。`matches` 只选指定路径及其子项，`overlaps` 还覆盖相关祖先。文件内容只在选中后读取，后续直接使用原始拼写的 `FileDelta`。Git 来源在大小写不敏感时使用 `:(icase,literal)`，其余使用 `:(literal)`。索引检查、原始差异和补丁共用同一组选项。

- 仅提取与传递普通 UTF-8 纯文本内容差异（含空文件）；拒绝二进制修改、权限/模式变更、重命名/复制元数据、SVN 属性变更、符号链接、空目录、大小写路径/目录层级碰撞及文件/目录同名互换。
- 来源为 Git worktree 时，在提取前检查选定范围内的未合并路径（`ls-files -u`）与 `assume-unchanged` / `skip-worktree` 隐藏索引标记，防止静默漏传改动。
- 提取与构造补丁时，`.git/info/attributes` 仅禁用 `text`/`eol`/`filter`/`ident`/`working-tree-encoding`（不全局覆盖 `diff`/`merge`，保留用户在 worktree 中原生 `git diff`/`git merge` 对 `.gitattributes` 的自治权），而 `svnwt diff` 补丁生成统一传入 `--text --no-ext-diff --no-textconv`，并按 `\n` 严格切分补丁行（避免文本内嵌 `\r` 伪造补丁头），对导出的最终补丁做且仅做一次完整覆盖校验（`svnwt merge` 双方向均直接基于提取的内存 `FileDelta` 执行，不生成 unified patch），绝不因 `binary`/`-diff`/`diff=<driver>`/`eol` 属性静默漏传文本改动。
- 路径过滤在内容读取前生效；Git 历史 blob 通过单次 `git cat-file --batch` 批量读取。

### 2. `worktree -> svn` 的文件级授权和原生合并

`SvnGroupPlan` 预先列出允许新增的文件、必要父目录和预期删除的文件。执行端按计划准备临时仓并复核现场。核验时将原生通知与工作副本状态、磁盘内容对照，原生通知不能自行扩大允许写入的集合。

- **单一计划与全分组前置检查（零写入）**：仅在 `target == "svn"` 时延迟检查 `svnadmin` 可用；按主树及各目录型 External 拆组构造 `SvnGroupPlan`（含 `PlannedDelta`、`ForcedAction`、`warnings`），供预演、正式执行与核验共用。
- **硬安全守卫（不可被 `--force` 绕过）**：
  - 校验主工作副本与受影响 External 的 `url`、`repository_uuid` 及拓扑一致；拒绝缺失 External、未登记嵌套 `.svn`、`wc-locked`、`switched`、已有未解决文本/属性/树冲突、本地未提交移动（`moved-to`/`moved-from`）、计划替换（`R`）、稀疏工作副本（通过 `svn info --xml` 识别 `depth=exclude` 或非 `infinity` 祖先）、大小写别名碰撞（磁盘/状态/External 前缀）、符号链接/Junction、二进制/非 UTF-8 目标文件，以及现有/本地修改/冲突属性和 `D`/`!` 路径的 `BASE` 属性（`svn proplist -r BASE --xml`）。
  - 所有 `svn add`（临时仓与目标 WC）均显式传入 `--no-ignore --no-auto-props` 并复核零属性，隔离客户端 `auto-props` 与仓库继承型 `svn:auto-props`。
  - 目标为目录、文件阻塞父路径、需恢复已删或缺失的受控父目录时，整个批次拒绝。不会扫描障碍目录来判断能否删除它。目标或父路径被 SVN 明确标为 `I` 时同样拒绝。执行文件动作前重新检查磁盘类型，避免误操作目录。
- **核心传递策略**：
  - **常规增删改**：微型临时仓固定引入 `payload/` 根目录（`r1` 始终提交 `payload/` 及所有将在 `svn merge` 前受控的父目录骨架与前像；`r2` 提交增删改，删文件绝不删父目录，校验提交版本为 `2`），以 `<repo_url>/payload@` 为源执行 `svn merge -c 2 --accept=postpone --allow-mixed-revisions`（零 `svn:mergeinfo` 污染）。目标无改动直接 `U`，不同位置改动执行真正三方合并 `G`，同位置重叠生成 **SVN 原生文本冲突 `C`**（`status: "conflicted"`，退出码 `3`，`svn commit` 硬拦截 `E155015`）。
  - **新增与同名文件**　新文件可以创建或浅层登记必要父目录，保留无关兄弟。若父目录显示为 `?`，SVN 可能不列出子项，此时已有文件的受控或忽略状态无法确认，整批拒绝。只有 SVN 明确标记为普通 `?` 的同名文件才可经 `--force` 授权处理。
  - **文件级授权**　可授权冲突默认整批拒绝，列出 `warnings`。以新增遇到 `?` 为例，授权后仅登记该文件，同内容直接完成。双方内容非空且不同时，以空前像触发原生 `add_add` 文本冲突。`svnwt` 不把 `--force` 传给 `svn merge`。
  - 对 `D` / `!` 文件目标同时检查磁盘类型和 `svn info --xml`。类型未知、元数据表明是目录或实际类型不符均拒绝。

| 来源与目标 | 默认行为 | 指定 `--force` 后 |
| --- | --- | --- |
| 新文件不存在，需要普通父目录 | 允许，只登记必要目录和新文件 | 同左 |
| 新增遇到同名普通 `?` 文件，含相同内容和空文件 | 拒绝并告警 `add_vs_unversioned` | 登记目标，按内容决定是否进入合并 |
| 修改、删除遇到普通 `?` 文件 | 拒绝并告警 | 仅登记后合并或删除该文件 |
| 忽略路径、已有文件状态不明、类型阻挡、已删或缺失的受控父目录 | 整批拒绝 | 仍拒绝 |
| 删除，目标普通文件为 `!` | 拒绝并告警 `delete_missing` | 仅对确认的文件执行 `svn delete`，记录完成的动作 |
| 删除，目标有本地修改或已 `svn add` | 即便内容等于 Git 前像也拒绝并告警 `delete_vs_edit` | 删除指定文件，核验磁盘和 SVN 状态 |
| 删除，目标文件已为 `D` 且无保留内容 | 已满足删除，无需写入 | 同左 |
| 普通修改清空非空受控文件 | 拒绝并告警 `empty_edit_onto_nonempty` | 保留原生三方合并，重叠修改登记文本冲突。无独立强覆动作 |
| 新增空文件遇到非空受控文件 | 拒绝并告警 `empty_add_onto_nonempty`，已删残留按其删除状态告警 | 完成 `truncate_empty_add` 后记录动作 |
| 修改遇到 `--keep-local` 文件 | 拒绝并告警 | 恢复 SVN 登记，保留本地字节，再按真实前像做原生三方合并 |

恢复保留文件前，先在文件同目录创建并同步 `.svnwt-keep-*.bak`，核对原件与副本，再执行 `revert` 和原子回写。回写核验通过才移除副本。中断或恢复失败时查看 `reason` 中的恢复路径。副本独立于临时仓，不参与临时仓清理。

- **预演（`--dry-run`）拆分与用完即删**：
  - 目标父目录已受控且能直接合并的项使用原生 `svn merge --dry-run`。新目录新增及空前像的同名新增按计划判断。若需要恢复已保留的本地修改，则在单独的临时仓内将工作副本更新至 r1，写入保留内容，用原生 `svn merge --dry-run --ignore-ancestry -c 2` 检查同一组前像、本地内容和后像。预演不改目标。干净返回 `applied`（0），预计冲突返回 `conflicted`（3）。
  - 在 `finally` 中清理临时仓。Windows 通过扩展路径处理深层 pristine 文件，仅在只读普通文件删除失败时清除只读位。清理失败须核对 `reason`，不得将整个 `.svnwt` 当成缓存删除。
- **逐类 XML 核验与保守归因**：
  - 按计划核验通知，删除需要 `D`，新增需要 `A`，修改需要 `U` / `G` 或原生文本冲突 `C`。已等于后像的修改允许无通知。正式执行只记录已完成的 `forced` 动作。查询状态前保存原生错误和冲突路径，再对照前后 XML、摘要和文件内容。计划外替换、删除、新增、冲突、跳过或证据不足均报告 `incomplete`（1），停止后续组。清理失败保留已确认的结果。

### 3. `svn -> worktree`（局部 `BASE == R` 核验 + 原生 `git cherry-pick --no-commit`）

- **前置只读检查**（零对象库/索引/工作区写入，任一失败返回 `status: "rejected"`、退出码 `1`）：
  - 校验目标 worktree 合法注册、工作区完全干净（无进行中 Git 操作、无未解决冲突 `ls-files -u`、无 `assume-unchanged` / `skip-worktree` 隐藏标记、无未提交/未跟踪改动；允许无关的本地忽略缓存），且已对齐当前本地基线 `R`（`W == R`）；
  - 有待传递差异时，对照当前基线 `R` 的来源清单硬校验受影响主树及目录型 External 的 `url`、`repository_uuid` 与拓扑，并批量比对受影响路径在基线 `R` 中的树对象与 blob：`M`/`D` 须满足 SVN `BASE` 字节与基线 `R` 严格一致，`A` 须在基线 `R` 中不存在且无祖先文件障碍（不要求原生 `svn` 全局单版本，无关文件的混合版本或远端无关提交不会阻塞传递）；
  - 校验受影响路径在目标 worktree 中无目录/父路径非目录障碍、无磁盘及 Git 索引大小写别名碰撞（遇非缺失 `OSError` 失败关闭）、不覆盖目标本地忽略文件，且受影响目标已提交索引 blob 为有效 UTF-8 文本（不读取无关文件如 `binary.dat`）。
- **`--dry-run`**：执行上述全部只读前置检查并输出执行计划与文件列表（`status: "planned"`），零工作区/索引/对象库写入，不建虚拟对象库或索引沙箱，不承诺精确冲突预测。
- **正式应用**：
  - 不触碰 `.svnwt/repo` 工作树及主 `.git/index`：在 `.svnwt/` 下通过一次性临时索引文件（`GIT_INDEX_FILE`）执行 `git read-tree <R>`、批量写入 `delta.after` blob 并通过 `git update-index --add --cacheinfo`（保留 `R` 原模式）/`--force-remove` 更新增删改，再 `git write-tree` + `git commit-tree -p <R>` 生成临时提交并立即删除临时索引文件；
  - 在目标 worktree 执行 `git -c merge.renames=false -c merge.directoryRenames=false cherry-pick --no-commit --strategy=recursive -Xno-renames <commit>`，禁止按目标的文件或目录改名重定向写入（变更进入暂存区与工作区，不产生虚假历史提交，不残留 `CHERRY_PICK_HEAD`），并通过 `git ls-files -u -z` 阶段编号直接归类新增冲突；
  - 应用后用 `git diff --cached --name-only -z --no-renames HEAD` 核对暂存范围。暂存路径和未合并路径必须都在选定文件内，目标已有相同内容时允许没有新增差异。出现额外路径时将其列入 `reason` 并返回 `incomplete`，不自动回滚。
  - Git 成功且无冲突、额外错误或选区外写入时报告 `applied`（0）。即使目标原来与传入内容不同、没有新增暂存变化，也遵循原生结果。
  - 仅出现选定路径内的原生冲突（`UU` / `AA` / `modify_delete`）、退出码为 `1` 且除预期的 `error: could not apply <commit>...` 外无其他执行错误 → `status: "conflicted"`（退出码 `3`）；因目标 worktree 合并前已保证干净，用户既可解冲突后 `git commit`，也可直接 `git reset --merge` 一键还原；
  - 同时存在其他执行错误或写入后状态查询异常 → 保守归类为 `status: "incomplete"`（退出码 `1`），保留双输出流诊断与已确认冲突明细，绝不误报为未尝试写入的 `rejected`。

## 结果结构与退出码

`svnwt merge` 与 `svnwt create <name> --from-svn` 使用相同的传递状态、分组和退出码。后者还提供 `workspace`、`operation`、`from_svn`，建仓阶段开始后提供 `baseline`。前置拒绝时未创建 worktree，显式请求的 `--sync` 可能已更新内部基线。

**选区和执行证据分开报告。** 两种入口在完整提取差异后记录排序的 `files`，此后若因 `BASE`、路径或来源校验失败而拒绝，仍保留已选文件。提取完成前失败时 `files` 为空。以 `status`、`groups`、`forced` 和 `conflicts` 判断实际执行情况。

以下是 `svnwt merge` 的 stdout JSON 示例。

```json
{
  "source": "feature-a",
  "target": "svn",
  "dry_run": false,
  "force": false,
  "status": "applied",
  "files": ["app.txt"],
  "conflicts": [],
  "forced": [],
  "groups": [
    {
      "path": ".",
      "status": "applied",
      "files": ["app.txt"],
      "conflicts": [],
      "forced": []
    }
  ]
}
```

| `status` | 含义 | CLI 退出码 |
| --- | --- | :---: |
| `applied` | 确认全部应用成功（或 SVN `--dry-run` 预演零冲突） | `0` |
| `planned` | Git `--dry-run` 只读执行计划与前置检查通过 | `0` |
| `conflicted` | Git 或 SVN 仅出现已确认的原生冲突（含 SVN `--dry-run` 冲突预测） | `3` |
| `rejected` | 前置检查拒绝，或常规模式遇结构性冲突告警整批拦截（详见 `warnings`）。正式应用未启动 | `1` |
| `incomplete` | 正式应用或 SVN 预演存在执行错误、核验缺失、意外树/属性冲突、部分未执行或清理/解锁失败。伴随错误的已知冲突与已完成 `forced` 均保留 | `1` |

捕获 Ctrl+C 时退出码优先为 `130`，在可输出的 JSON 中附带 `interrupted: true`。正式应用启动后整体为 `incomplete`，已完成组保留结果，执行中组标为 `incomplete`，尚未执行的组为 `not_run`。若中断发生在解锁后的最后一条进度提示，全部分组都可能已经完成。`create --from-svn` 仍会报告已知的 `workspace` 和 `baseline`。预演务必检查 `dry_run` 字段，退出码 `0` 或 `3` 均不代表已写入。

- **stdout**：仅输出约定 JSON 或 `diff` 原始 Git unified Patch 字节流。
- **stderr**：输出执行阶段、耗时、完整转发的原生 SVN/Git 输出及关键摘要提示（区分冲突预测与正式冲突解决提示、常规模式告警提示 `--force`，不重复重放已输出的原生错误日志）。
