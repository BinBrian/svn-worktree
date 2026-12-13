# 子系统：差异交换

涉及模块：`src/svnwt/patch.py`、`src/svnwt/files.py`、`src/svnwt/svn.py`。

## 命令一览

```sh
svnwt diff feature-a
svnwt diff svn
svnwt diff feature-a --base <commit>
svnwt merge svn feature-a --dry-run
svnwt merge svn feature-a
svnwt merge feature-a svn
svnwt merge feature-a feature-b --path src/module
```

## 差异范围

| 来源及选项 | 差异范围 |
| --- | --- |
| `svn` | 原生 SVN 主工作副本（含目录型 External）的受控修改、已 `svn add` 新增与已 `svn delete` 删除 |
| worktree 默认 | 该 worktree 当前有效基线（自动识别已合入的合法基线提交）到当前工作文件的累计净差异（含暂存与未暂存；新文件须先 `git add`） |
| worktree `--base <commit>` | 显式指定 Git 比较起点，适用于自行变基/重置历史后重选参照 |
| `--path <relative-path>` | 相对于来源工作区的代码根目录，与当前目录无关。例如过滤 `worktrees/feature-a/src/module` 时传 `--path src/module`。可重复指定，在读取文件内容前生效 |

## 提取与合并准则

1. **内容解耦**：仅迁移普通 UTF-8 纯文本内容差异（含空文件），双方版本历史独立维持，复核与正式提交由用户自主完成。
2. **范围明确**：仅提取受控修改、删除及已登记新增（`git add` / `svn add`），拒绝二进制修改、权限/模式变更、重命名/复制元数据、SVN 属性变更、符号链接、空目录及单次补丁内文件/目录同名互换。
3. **前置预检**：
   - 写入前在隔离临时目录仅准备受影响文件完成 `git apply --check` 与内容校验（支持 `--dry-run`），命中异常整次拒绝，目标工作区保持原样。
   - 检查目标时同时覆盖 Git 暂存区、工作区、未跟踪/忽略文件、进行中 Git 操作，以及 SVN 属性/树冲突、工作副本锁、未检出 External 与忽略项。
4. **交付隔离**：
   - 合入 `svn` 前校验原生主工作副本 URL 与 `repository_uuid` 未偏离冻结身份，且要求版本化状态干净（确保单次交付单一任务，允许无关未跟踪文件存在）；落盘后按所属工作副本（主树或各 External）分批执行 `svn delete` 与 `svn add --parents --no-ignore`。
   - 从已 `svn switch` 的原生 SVN 工作副本向 worktree 提取纯文本差异允许执行，但反向合入 `svn` 会被来源身份校验拒绝。
   - 合入 worktree 仅更新工作区文件，不改写目标暂存区。
5. **批量与性能约束**：按 SVN/Git 提供的变更路径按需读取内容；Git 历史 blob 通过单次 `git cat-file --batch` 批量读取；SVN `info` / `proplist` / `add` / `delete` 按所属工作副本分批打包调用。

## 输出约定

- **stdout**：仅输出约定 JSON（确保 ASCII 安全编码）或 `diff` 原始 Git unified Patch 字节流。
- **stderr**：输出执行阶段、耗时及实时转发的原生 SVN/Git 进度与诊断日志（保留 `\r` 回车刷新，避免重复末行与失败日志重放）。
