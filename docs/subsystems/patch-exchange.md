# 子系统：差异交换

`patch.py` 编排差异提取和补丁生成。`files.py` 和 `svn.py` 处理路径与来源。`svn_patch.py` 和 `git_apply.py` 分别检查目标并调用原生工具。`transfer.py` 保存差异和本次执行结果，`cli.py` 负责输出和退出码。

## 命令一览

```sh
svnwt diff feature-a
svnwt diff svn
svnwt diff feature-a --base <commit>
svnwt merge feature-a svn --dry-run
svnwt merge feature-a svn --path src/module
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
- 提取与构造补丁时，`.git/info/attributes` 仅禁用 `text`/`eol`/`filter`/`ident`/`working-tree-encoding`（不全局覆盖 `diff`/`merge`，保留用户在 worktree 中原生 `git diff`/`git merge` 对 `.gitattributes` 的自治权），而补丁生成统一传入 `--text --no-ext-diff --no-textconv`，并按 `\n` 严格切分补丁行（避免文本内嵌 `\r` 伪造补丁头），对每份最终补丁做且仅做一次完整覆盖校验（`merge -> svn` 不再生成并丢弃整仓 `raw_patch`），绝不因 `binary`/`-diff`/`diff=<driver>`/`eol` 属性静默漏传文本改动。
- 路径过滤在内容读取前生效；Git 历史 blob 通过单次 `git cat-file --batch` 批量读取。

### 2. `worktree -> svn`（原生 `svn patch`）

- 每组都以预期文件清单核对原生路径通知。单独出现的 `rejected hunk`、跳过通知、非零文本冲突、属性冲突、树冲突或跳过统计均足以判定 `incomplete`。通知缺失时由 `reason` 说明无法确认的路径或缺少的明细。只有本次新增且能唯一确认的拒绝文件进入 `reject_files`。即使确认不了拒绝文件，仍保留 `rejected` 中的已知目标路径。
- 同时检查 SVN 状态中的 `props` 和文件现有属性。目标文件本地修改或删除属性时拒绝写入，包括删除最后一个属性。目标文件和相关祖先的 `props="conflicted"` 也会阻止应用。

- **来源身份与安全守卫**：校验主工作副本与受影响目录型 External 的 `url`、`repository_uuid` 及 External 拓扑未偏离来源基线清单；拒绝缺失 External（含大小写不敏感目标上的大小写别名路径）、未登记嵌套 `.svn`、`wc-locked`、已 `svn switch` 的子路径、目标未提交本地移动（`moved-to`/`moved-from`）、大小写不敏感目标上的路径/目录及 External 前缀大小写别名碰撞（覆盖干净受控目录、脏目录、已计划删除目录以及基线/缺失/已移除的 External 路径）、独立 CR（`\r`）换行、已有 SVN 文件属性的目标文件、非 UTF-8/二进制目标文件、空文件新增落到已有非空受控文件（避免 `svn patch` 0-hunk 静默无操作）、文件/目录类型障碍，以及祖先目录或目标文件本身在目标 SVN 中已计划删除或替换（`D` / `R`，防止 `svn patch` 将已删路径静默恢复为 `R` 或绕过原有文件属性保护）。
- **删除前像校验与空目录删除防护**：
  - 对任何文件删除补丁（`after is None`），若目标文件在磁盘存在且非未受控/忽略项，则校验目标文件内容与补丁前像严格字节一致；若目标存在本地未提交修改，则在正式写入前直接拒绝（`status: "rejected"`），避免静默丢弃本地编辑（目标缺失或为未受控/忽略文件时保留原生 `svn patch` 跳过语义）。
  - 正式操作只对含删除的分组执行额外的 `svn patch --dry-run`。每个预期删除路径须有 `D` 通知或明确对应的拒绝、跳过记录。缺少依据或出现计划外删除时，在任何正式写入前返回 `rejected`。显式预演每组只执行一次。
  - 正式执行后再次检查每组删除通知，包含原本未计划删除的分组。若实际删除超出计划或无法确认预期删除，返回 `incomplete`，在 `reason` 列出路径并停止后续分组。外部进程仍可能在检查与应用之间改变目标，不能保证自动恢复。
- **全分组前置准备与直接应用**：按主树及各 External 将净差异拆分为独立 WC 相对补丁，先完成**全部分组**的补丁生成、落盘及上述前置检查，再依次执行原生 `svn patch`（`--dry-run` 时执行原生 `svn patch --dry-run`，零工作区写入）。一旦首个正式 `svn patch` 启动，后续任意异常、非零退出码或临时补丁目录清理失败（`OSError`）一律保守标为 `incomplete`（绝不误报为 `rejected`），保留全部已完成分组结果并将未执行分组标为 `not_run`。
- **接受部分应用与补丁拒绝**：
  - 允许目标 `svn` 存在未提交修改；不重叠上下文自动应用，无法匹配的 hunk 由 SVN 原生写出 `.svnpatch.rej`，未受控障碍路径由 SVN 原生跳过（`Skipped`）。
  - **绝不仅凭 `svn patch` 退出码判断成功**（SVN 1.15 在存在 rejected hunk / skipped 时仍返回 `0`）：`svnwt` 按固定 10 列前缀解析原生 `C`/`A`/`R` 通知以保留文件名中的前导空格，并通过每父目录 $O(1)$ 分桶缓存精确核查实际生成的 `.svnpatch.rej` / `.<digits>.svnpatch.rej` 路径（排除同批实际新增的版本化文件、避免前缀误碰撞；即使拒绝文件扫描发生 I/O 异常也完整保留已解析的 `rejected` 与 `skipped`），将结果记为 `incomplete` 并返回退出码 `1`；对未生成 `.rej` 的跳过项，在 stderr 给出含必要 `-C` 与 `--path=<arg>` 形式的 `svnwt diff` 补丁获取命令（Windows 下采用 PowerShell 单引号字面量转义，同时覆盖 `@` 等特殊字符，防止 `$var` 展开及 `-C @proj` 参数展开/splatting）。
  - 多 External 场景下，单个 WC 出现正常补丁拒绝/跳过不阻断其他独立 WC 继续执行，结果按 WC 分组如实报告；若发生真实执行异常则中止后续分组并将其标为 `not_run`。
  - 明确接受 `svn patch` 原生局限（无完整三方合并、不登记 `.svn/wc.db` `C` 状态、不阻止提交），交由操作者在原生 SVN 工作副本直接检查、修改、清理 `.svnpatch.rej` 并提交。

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
  - 全部干净应用（退出码 `0` 且无新增冲突）→ `status: "applied"`（退出码 `0`）；
  - 仅出现选定路径内的原生冲突（`UU` / `AA` / `modify_delete`）、退出码为 `1` 且除预期的 `error: could not apply <commit>...` 外无其他执行错误 → `status: "conflicted"`（退出码 `3`）；因目标 worktree 合并前已保证干净，用户既可解冲突后 `git commit`，也可直接 `git reset --merge` 一键还原；
  - 同时存在其他执行错误或写入后状态查询异常 → 保守归类为 `status: "incomplete"`（退出码 `1`），保留双输出流诊断与已确认冲突明细，绝不误报为未尝试写入的 `rejected`。

## 结果结构与退出码

`svnwt merge` 与 `svnwt create <name> --from-svn` 使用相同的传递状态、分组和退出码。后者还提供 `workspace`、`operation`、`from_svn`，建仓阶段开始后提供 `baseline`。前置拒绝时未创建 worktree，显式请求的 `--sync` 可能已更新内部基线。

以下是 `svnwt merge` 的 stdout JSON 示例。

```json
{
  "source": "feature-a",
  "target": "svn",
  "dry_run": false,
  "status": "applied",
  "files": ["app.txt"],
  "conflicts": [],
  "rejected": [],
  "reject_files": [],
  "skipped": [],
  "groups": [
    {
      "path": ".",
      "status": "applied",
      "files": ["app.txt"],
      "conflicts": [],
      "rejected": [],
      "reject_files": [],
      "skipped": []
    }
  ]
}
```

| `status` | 含义 | CLI 退出码 |
| --- | --- | :---: |
| `applied` | 确认全部应用成功（或 SVN `--dry-run` 预演零拒绝/零跳过） | `0` |
| `planned` | Git `--dry-run` 只读执行计划与前置检查通过 | `0` |
| `conflicted` | Git 仅出现已确认的原生冲突（`UU` / `AA` 等） | `3` |
| `rejected` | 前置检查拒绝，或显式预演确认会删除计划外路径而触发安全保护。正式应用未启动 | `1` |
| `incomplete` | 正式应用或 SVN 预演存在拒绝、跳过、执行错误、部分未执行或结果无法确认。伴随错误的 Git 冲突保留在 `conflicts` | `1`（SVN 预演原为 `0`） |

捕获 Ctrl+C 时退出码优先为 `130`，在可输出的 JSON 中附带 `interrupted: true`。正式应用启动后整体为 `incomplete`，已完成组保留结果，执行中组标为 `incomplete`，尚未执行的组为 `not_run`。预演务必检查 `dry_run` 字段，退出码 0 不代表已写入。

- **stdout**：仅输出约定 JSON 或 `diff` 原始 Git unified Patch 字节流。
- **stderr**：输出执行阶段、耗时、完整转发的原生 SVN/Git 输出及关键摘要提示（含 `.svnpatch.rej` 路径与跳过项原始补丁获取提示，不重复重放已输出的原生错误日志）。
