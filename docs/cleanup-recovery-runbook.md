# 清理受阻：本机排查与恢复

本流程面向可信本机管理员。项目清理立即撤销访问，执行器在后台重试；只有已知数据处理完成才进入 `RESIDUAL_REVIEW`，这仍不代表备份或物理介质已擦除。不要为了让回执变绿而删除数据库记录、解除任务屏障或手工删除归属不明的文件。

1. 确认 API 和执行器使用同一实例的项目库、任务库、上传目录和产物目录，检查执行器是否运行。监听模式默认每 15 分钟重试。执行器比较已绑定的实例标识并拒绝不一致或未绑定的组件；标识不能识别同一实例的旧副本或被复制的标识。缺失路径应先找回并核实原数据，不要用新建空目录替代。绑定、备份和故障恢复见 [实例归属指引](instance-identity-runbook.md)。配置正确后重启执行器并等待一次清理。
2. 本机运行只读报表，记录项目编号、实时 `blocker`、`lastAttempt.reason` 和 `observedAt`，再检查页面回执：

   ```powershell
   .venv/Scripts/python workers/media/cleanup_report.py (Join-Path $work 'projects.sqlite') --jobs-db (Join-Path $work 'jobs.sqlite')
   ```

   `blocker` 是查询时能观察到的阻塞，`lastAttempt` 是执行器上次尝试的脱敏快照，并发执行器或环境变化均可能令其过时；没有记录不能说明清理正常。旧执行器不会写入此记录，数据库不可写或诊断表不可用时记录也可能缺失。报表含项目编号，应仅供本机管理员查看。
3. 根据观察排查，排除问题后让执行器重试并刷新回执：

   | 原因 | 处理方向 |
   | --- | --- |
   | `CONFIGURATION_REQUIRED` | 核对执行器是否配置项目库、任务库、上传和产物目录；使用 README 的完整启动命令。 |
   | `ARTIFACT_DIRECTORY_UNAVAILABLE` | 核实原产物目录存在且执行器有权限访问；不要用新建的空目录代替原目录。 |
   | `UNCONFIRMED_EXECUTION` | 先等待任务自行确认退出；如因异常退出长期受阻，按下方步骤检查，无法证明停止时继续保留屏障。 |
   | `CONSISTENCY_REVIEW` | 项目、素材、任务的归属或引用不一致；停止相关写入并由管理员排查。不要修改归属或回收记录来绕过检查。 |
   | `ARTIFACTS_REMAIN` | 检查文件占用、访问权限和执行器日志；未知内容、链接和无法确认归属的目录不会自动删除。 |
   | `UPLOAD_CLEANUP_PENDING`、`PROJECT_CLEANUP_PENDING` | 状态可能在并发操作中变化，也可能有文件或数据条件未满足；检查同一实例配置、文件占用、权限及日志，再重试。 |
   | `CLEANUP_ERROR` | 本次异常仅记录固定类别，不保存异常文本或内部路径；检查服务状态、数据库可用性、目录权限和其他本机日志。 |
   | `DIAGNOSTICS_UNAVAILABLE` | 实时诊断不可用；检查任务库配置、任务元数据及未确认的孤儿执行。不能将此状态视为已清理，也不要仅为消除此提示删除异常记录。 |

4. 再次运行报表。进入 `RESIDUAL_REVIEW` 后，可在确认写入已停止、路径完整且匹配的前提下，按 README 使用 `storage_admin.py verify-project` 检查已知残留。结果只覆盖指定范围；备份、未知文件、SQLite 日志或物理介质需另行处理。

遇到 `CONSISTENCY_REVIEW` 或无法归属的任务元数据时，管理员可在核对实例来源并停止相关写入后，运行项目范围的只读诊断：

```powershell
.venv/Scripts/python workers/media/execution_admin.py (Join-Path $work 'jobs.sqlite') diagnose-project (Join-Path $work 'projects.sqlite') '项目编号' --uploads-db (Join-Path $work 'uploads/uploads.sqlite') --limit 100
```

命令只接受尚未完成清理的项目，检查已配置组件与独立实例编号；恢复实例还须设置独立记录的 `CUTFLOW_RECOVERY_ID`。`projectIssues` 和 `jobs[].issues` 给出固定类别，例如 `UPLOAD_ACTIVE_RETIREMENT_CONFLICT`、`UPLOAD_REFERENCE_OWNER_MISMATCH`、`JOB_OWNER_MISMATCH`、`JOB_PROJECT_REFERENCE_CONFLICT` 或 `JOB_ARTIFACT_INVALID`；`jobs` 还会列出存在未确认执行的相关任务，`scope` 区分项目、待回收素材或两者。素材仍被活动项目引用时，不将素材分析任务作为回收任务列出。`unattributedMalformedJobs` 是无法确定关联的损坏任务数量，`unconfirmedOrphanExecutions` 是未确认的孤儿执行数量；它们不代表与当前项目无关。`truncated=true` 表示结果超过所选上限，可提高 `--limit` 到最多 1000；更大的结果需进一步人工排查。报告包含项目和任务编号，应按敏感本机数据保护，但不包含账号、令牌、原文、产物名或路径。

此报告是跨库非原子观察，不确认进程退出、不自动修复、不授权删除；空问题列表不代表清理或物理擦除已完成。根据可信记录核实来源后处理原因，再让执行器重试。不要为使报告通过而改写归属或删除异常记录。

若项目诊断报告无法归属的损坏任务或未确认孤儿执行，可在确认相关写入者停止后，使用本机全局只读定位：

```powershell
.venv/Scripts/python workers/media/execution_admin.py (Join-Path $work 'jobs.sqlite') diagnose-global (Join-Path $work 'projects.sqlite') --kind malformed --confirm-offline --limit 100
.venv/Scripts/python workers/media/execution_admin.py (Join-Path $work 'jobs.sqlite') diagnose-global (Join-Path $work 'projects.sqlite') --kind orphan --confirm-offline --limit 100
```

`malformed` 定位任务文档不是有效 JSON 对象的记录；`orphan` 按缺少任务行的编号汇总尚未确认退出的执行数量，不输出执行令牌。输出的合法任务编号仍是敏感运维数据；非法编号只计入 `invalidIdentifierRecords`，不会回显。`nextAfter` 非空时以 `--after <nextAfter>` 读取下一页，分页期间须持续停写。命令核对实例及恢复编号，不证明项目归属、原进程和后代已停止，也不会自动修复或删除记录。应使用可信来源核实并恢复必要记录，在独立确认执行及后代停止后才按既有流程处理；无法确认时继续保留屏障。

项目关联任务清理和已回收素材清理在任何任务文档不是严格 JSON 对象、或存在未确认孤儿执行时会保守暂停，因而一个账号的异常可能暂时阻塞其他账号的项目清理；这与只读报表的“诊断不可用”一致，不代表可跨账号访问数据。执行器独立的过期上传和可识别失效产物清理仍可能运行；如需保全现场，应按本机流程停止执行器及其他写入者。排除原因后由执行器重试。旧版 API 和执行器不具备这一屏障，升级时须停止旧进程，不要混跑。

## 未确认退出的特殊处理

`execution_admin.py list-project` 只读列出待清理项目的候选未确认执行，以及原素材已进入回收时相关的分析执行；素材仍被活动项目共享时不会列出分析执行。输出的任务编号和内部令牌属于敏感运维数据，仅在可信本机查看和保存；旧版位置参数方式还可能将令牌留在本机进程列表或终端历史中，应控制访问并按本机策略处理历史记录。遇到损坏、无法归属或跨账号元数据时命令拒绝给出候选；旧执行器产生的异常数据也可能需要人工排查。

项目列表与清理使用相同的严格元数据和未确认孤儿屏障。全局 `execution_admin.py <任务库> list` 在任务库的只读快照中检查未确认孤儿及运行中任务的执行记录；发现记录缺失，或有效租约对应的执行已标记停止时返回 `JOB_EXECUTIONS_UNVERIFIABLE`，不会输出部分列表。已确认停止且租约已过期的执行不再列出。全局列表不判断项目归属，仍会输出令牌，必须保护；出现错误时先停写并用上面的全局诊断及可信来源核查，不要删除记录消除错误。列表不能证明进程退出或数据完整；旧版命令可能静默遗漏异常。

列表是跨库、非原子的快照，空列表不代表没有其他进程、没有其他数据或备份属于同一时点。工具不记录或验证执行进程 PID、后代或运行主机，不能独立确定停止状态；必须通过对应环境的独立证据确认执行及所有后代均已结束。仅凭租约到期、服务重启或 `activeLease=false` 不足以确认；无法证明时不要执行确认命令。

```powershell
.venv/Scripts/python workers/media/execution_admin.py (Join-Path $work 'jobs.sqlite') list-project (Join-Path $work 'projects.sqlite') '项目编号'
# 仅在独立确认该次执行及其后代全部结束后；PowerShell 7：
$executionToken = Read-Host -MaskInput '执行令牌'
$executionToken | .venv/Scripts/python workers/media/execution_admin.py (Join-Path $work 'jobs.sqlite') confirm-stopped '任务编号' --token-stdin --projects-db (Join-Path $work 'projects.sqlite')
Remove-Variable executionToken
```

标准输入模式接受不超过 128 字节的单行可打印 ASCII 令牌，输入后须结束标准输入（上述管道会自动关闭）；令牌不在命令参数或结果中回显。`list-project` 的结果仍包含令牌，终端录屏、进程内存和管道仍需保护。不符合新输入限制的旧令牌可使用原位置参数，但可能出现在进程列表及终端历史。确认命令不会杀死进程；它解除该次执行的清理屏障。错误确认可能导致正在使用的文件被删除或迟到的处理继续运行。执行器重试后还需复核回执和已知残留。观察记录只是本机数据库快照，不是防篡改审计日志，也不具备跨库原子快照保证。

确认后任务可以暂时仍为 `RUNNING`：只要对应执行记录已确认且租约已过期或不存在，项目列表会继续展示该项目的其他未确认执行，一致性备份也可继续。没有匹配记录或有效租约与确认停止矛盾时仍会拒绝；以上行为不替代对进程和后代已退出的独立核实。
