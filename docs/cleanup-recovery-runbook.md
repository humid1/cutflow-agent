# 清理受阻：本机排查与恢复

本流程面向可信本机管理员。项目清理立即撤销访问，执行器在后台重试；只有已知数据处理完成才进入 `RESIDUAL_REVIEW`，这仍不代表备份或物理介质已擦除。不要为了让回执变绿而删除数据库记录、解除任务屏障或手工删除归属不明的文件。

1. 确认 API 和执行器使用同一实例的项目库、任务库、上传目录和产物目录，检查执行器是否运行。监听模式默认每 15 分钟重试。配置正确后重启执行器并等待一次清理；执行器启动可能创建缺失目录，因此须先核实路径确实是原实例路径。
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
   | `DIAGNOSTICS_UNAVAILABLE` | 实时诊断不可用；检查任务库配置和数据库健康，不能将此状态视为已清理。 |

4. 再次运行报表。进入 `RESIDUAL_REVIEW` 后，可在确认写入已停止、路径完整且匹配的前提下，按 README 使用 `storage_admin.py verify-project` 检查已知残留。结果只覆盖指定范围；备份、未知文件、SQLite 日志或物理介质需另行处理。

## 未确认退出的特殊处理

`execution_admin.py list` 输出任务编号和内部执行令牌，属于敏感运维数据，仅在可信本机查看和保存。必须通过本机进程及其子进程的独立证据确认对应执行及后代均已结束；仅凭租约到期、服务重启或报表中的 `activeLease=false` 不足以确认。确实无法确认时不要执行下一条命令。

```powershell
.venv/Scripts/python workers/media/execution_admin.py (Join-Path $work 'jobs.sqlite') list
# 仅在独立确认该次执行及其后代全部结束后：
.venv/Scripts/python workers/media/execution_admin.py (Join-Path $work 'jobs.sqlite') confirm-stopped '任务编号' '执行令牌'
```

确认命令不会杀死进程；它解除该次执行的清理屏障。错误确认可能导致正在使用的文件被删除或迟到的处理继续运行。执行器重试后还需复核回执和已知残留。观察记录只是本机数据库快照，不是防篡改审计日志，也不具备跨库原子快照保证。
