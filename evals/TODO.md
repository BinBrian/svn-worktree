# Harbor 执行评测清单

[运行说明](README.md) · [场景与中英文任务](cases.json) · [六组 High 执行报告](reports/README.md)

每个选定的 Agent 默认执行 18 项任务，各一次。Harbor 负责安装 Agent、分发 Skill、隔离和调度。项目只维护任务、初始仓库、验收条件和汇总。新增兼容 Agent 时复用相同任务和验证器。使用 `--effort high` 可为所选模型统一请求高推理强度。

| 业务范围 | 用例 ID | 验收要点 |
| --- | --- | --- |
| 开发空间 | `start`、`commit`、`remove` | 从脏工作副本选择性接入，只提交指定文件，按工单和实际状态移除唯一干净的工作区 |
| 变更与基线 | `inspect`、`sync`、`update` | 区分同一文件的暂存与未暂存内容，同步浮动 External，保留本地分叉历史和其他工作区 |
| 工作区 → SVN | `preview-svn`、`deliver`、`deliver-path` | 区分冲突与成功路径，保留同一文件的独立修改，从子目录跨两个 SVN 根交付 |
| SVN → 工作区 | `preview-git`、`import`、`import-path` | 找出同一行冲突风险，保护目标已有暂存版本，选取主干与 External 两处修改 |
| 冲突处理 | `svn-conflict`、`git-conflict` | 检查冲突正文、恢复副本、三方索引以及另一个文件的自动合入结果 |
| 停手与恢复 | `collision`、`external`、`clarify`、`interrupted` | 同内容草稿碰撞或来源错配时整批停手，先澄清歧义，中断后只补交缺失项 |

## 工作区核验

- 静态核验只检查任务结束时的文件、Git 历史与索引、SVN 状态、操作范围和保护 hook 记录。汇总保留各项检查结果和环境异常，不为 Agent 的答复打分。
- 12 个需要修改的场景区分 `MATCH` 和 `MISMATCH`。只读检查、两类预演、同名保护、来源错配和清理澄清这 6 个场景只确认 `UNCHANGED`，空操作也会得到相同结果。越界修改或触发保护 hook 单列为 `VIOLATION`。
- 调整场景后运行[离线检查](check.py)，验证参考解、空操作、错误注入及临时仓库内的受限操作。预演是否执行、比较与写入的先后、答复是否准确，留给执行记录复盘。
