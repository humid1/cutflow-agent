# 本机一致性备份与恢复

本流程使用 `workers/media/backup_admin.py` 为一个实例生成受检备份，并恢复到**不存在的新目录**。备份包含项目库、任务库、上传目录及上传库、产物目录，以及配置了认证时的账号库；模型文件、FFmpeg、外部配置和系统临时文件不在范围内。备份包含明文素材、原话、账号信息、相对文件名和摘要，应按敏感数据保护目录及备份介质，单独控制 Windows ACL 或其他系统的访问权限。

## 备份前：停止写入并核对来源

1. 停止 API、所有执行器、媒体子进程及其他可能修改数据库或文件的程序；独立确认它们和后代已退出。`--confirm-offline` 是操作者的声明，工具**不能自动证明**所有文件写入者已停止。数据库写锁可以阻止备份期间的数据库写入，但不能阻止其他程序直接写文件。
2. 独立设置已记录的 `CUTFLOW_INSTANCE_ID`；如果源实例是本工具恢复出的实例，还须设置该次恢复的 `CUTFLOW_RECOVERY_ID`。检查各路径属于同一实例、同一恢复批次。如果源是旧版手工备份或未标记副本，工具无法追溯它们是否早已混用。
3. 备份目录的父目录须存在，目标目录本身不得存在，且不能位于上传或产物目录内。示例使用已配置认证的实例：

   ```powershell
   $work = Join-Path $env:LOCALAPPDATA 'CutFlowDev'
   $backup = Join-Path $work 'backups/snapshot-001'
   New-Item -ItemType Directory -Force -Path (Split-Path $backup) | Out-Null
   $record = .venv/Scripts/python workers/media/backup_admin.py create $backup --projects (Join-Path $work 'projects.sqlite') --jobs (Join-Path $work 'jobs.sqlite') --uploads (Join-Path $work 'uploads') --artifacts (Join-Path $work 'artifacts') --auth (Join-Path $work 'auth.sqlite') --confirm-offline | ConvertFrom-Json
   if (-not $record.backupId -or -not $record.manifestSha256) { throw '备份未完成，请检查输出' }
   ```

   如果该实例确实没有认证库，省略 `--auth`，并明确传入 `--confirm-no-auth`；若检测到带账号归属的数据，仍会拒绝备份。备份返回的 `unconfirmedExecutions` 是快照中没有退出确认的执行数量，并不证明进程停止。
4. 将返回的 `instanceId`、`backupId`、`manifestSha256` 和 `hasAuth` 保存在**备份目录之外的可信记录**。之后核验使用该记录，而不是从待核验备份自行推导摘要。清单摘要不是签名；若备份和独立记录都能被修改，无法防篡改或防回滚。

工具在获得各 SQLite 数据库写锁后，使用 SQLite 备份接口捕获 WAL 中已提交数据，并对复制前后的目录文件进行摘要比对。它检查 SQLite 完整性和外键、活动项目与素材的归属及素材大小/摘要、已记录的账号归属和异常执行记录；这不是对所有业务关系或文件历史的证明。锁失败、发现源变化、关联不明或文件/目录链接时会停止，未完成目录保留 `.cutflow-backup-incomplete`，不能作为有效备份。无法获得一致状态时可先保留只读取证副本，但不要将其当作已验证备份。

工具还会核对任务载荷和结果中可识别的项目编号，以及任务载荷中的上传编号：对应项目或素材仍存在时，其所有者须与任务相同，无主记录也按无主比较。发现冲突返回 `BACKUP_JOB_OWNERSHIP_MISMATCH`，创建阶段保留未完成标记；旧备份核验和恢复也会拒绝此类冲突。请停写并保留现场，从可信记录核实任务及资源归属，修复原始数据后在新目录备份，或寻找一致的备份；不要仅为通过检查而改写所有者。目标已删除、编号无法识别或任务内容无法解析时，本项检查不能确认其归属，也不能证明这些任务可恢复或可访问。

可在确认所有写入者和后代停止后，针对原实例运行只读诊断（恢复实例需额外设置独立记录的 `CUTFLOW_RECOVERY_ID`）：

```powershell
.venv/Scripts/python workers/media/backup_admin.py diagnose-job-ownership --projects (Join-Path $work 'projects.sqlite') --jobs (Join-Path $work 'jobs.sqlite') --uploads (Join-Path $work 'uploads') --artifacts (Join-Path $work 'artifacts') --auth (Join-Path $work 'auth.sqlite') --confirm-offline --limit 50
```

无认证实例须省略 `--auth` 并明确添加 `--confirm-no-auth`。输出包含任务编号、字段、问题类型和可识别的目标编号，不含账号、原文或路径；这些编号仍是敏感元数据，需控制报告访问。`OWNER_MISMATCH` 表示现存目标与任务所有者不一致；`TARGET_MISSING` 只表示未找到目标，可能与清理有关；`REFERENCE_INVALID` 和 `DOCUMENT_INVALID` 表示该引用或文档无法核验。`nextAfter` 非空时在同一停写状态下用 `--after <nextAfter>` 读取下一页。结果是跨库只读观察，不能证明数据完整或写入者停止，也不自动修复；不同页之间数据变化会影响分页，故必须保持停写。发现非法任务编号时返回 `DIAGNOSTIC_JOB_ID_INVALID`，需保留现场人工检查，不回显非法值。确认并修复来源后，在新目录重新备份；该命令不绕过原有恢复锁。

SQLite 快照持续因锁而无法推进时会返回 `BACKUP_DATABASE_BUSY`，避免无限重试。停止占用源数据库或备份目标的程序，确认所有写入者及后代已退出后，在另一个新目录重新备份；保留原未完成目录供排查，不要移除标记后当作有效备份。文件摘要检查不能替代停写确认，也不能排除检查窗口外的直接文件修改。

异常退出后的任务可能仍显示 `RUNNING`。如果当前令牌有执行记录，且其租约已过期或不存在，管理员在独立确认进程和后代都已退出后记录停止确认，即可备份该过渡状态；恢复仍会取消该任务。未确认的其他执行继续计入备份并在恢复后保留屏障。缺少当前执行记录、存在未确认孤儿，或有效租约对应的执行已标记停止时返回 `BACKUP_EXECUTION_UNVERIFIABLE`，不能通过删除记录绕过。租约依赖系统时钟，时钟回拨可能使先前已过期的租约重新被视为有效，导致后续核验拒绝；应核实时间与执行来源，不应更改记录以通过检查。

尚未关联项目但仍可使用的已完成上传会检查大小和整文件摘要；未过期的续传记录检查偏移、文件长度，以及新版本记录的已提交分段摘要。缺失、断裂或不匹配的分段证据返回 `BACKUP_UPLOAD_INVALID`；孤立外键记录会被数据库完整性检查拒绝。未完成备份目录保持标记；应先保留现场、从可信来源调查和修复，再在新目录重试，不要直接改写偏移或摘要。文件先写入、偏移尚未提交时可能留下额外尾部：备份保留尾部，恢复后从已提交偏移续传会先截断它。过期上传和已建立回收屏障的素材允许保留部分清理状态，恢复后仍按原清理流程处理，过期时间不会重置。

旧版本已有的部分前缀没有独立分段证据。升级迁移会记录该未知前缀的长度，只为升级后的新写入建立证据，不将旧字节追认为已验证。`create`、`verify`、`restore`、`verify-restored` 的结果中，`unverifiedPrefixUploads` 和 `unverifiedPrefixBytes` 表示仍可用的未完成上传中无法核验的旧前缀数量和字节；为零也不代表备份的其他内容全部可信。历史备份缺少证据表时同样按未知计算；若偏移已达到文件大小且整文件摘要通过，则该文件的完整内容已核对。结果是按当前数据重新计算的观察，不写入原有备份清单。上传完成仍需核对整文件摘要。升级前必须停止旧版 API 和执行器，不能混跑；旧版写入不会维护新证据。分段摘要不防止能同时修改数据库与文件的本机攻击者，也不证明断电持久化。

如果上传文件或证据异常，停止 API、执行器及其他写入者后，可对**源实例**进行只读定位：

```powershell
.venv/Scripts/python workers/media/backup_admin.py diagnose-upload-integrity --projects (Join-Path $work 'projects.sqlite') --jobs (Join-Path $work 'jobs.sqlite') --uploads (Join-Path $work 'uploads') --artifacts (Join-Path $work 'artifacts') --auth (Join-Path $work 'auth.sqlite') --confirm-offline --limit 50
```

命令使用独立记录的 `CUTFLOW_INSTANCE_ID`；恢复实例还需 `CUTFLOW_RECOVERY_ID`，无认证实例省略 `--auth` 并明确加 `--confirm-no-auth`。报告中的 `integritySchema` 区分当前、旧版、缺表和所需列不完整；问题包括文件缺失、截短或过大、分段证据异常、完整摘要不符及旧前缀未知。`UNCOMMITTED_SUFFIX` 可能是异常退出后可安全截除的尾部，不代表已提交前缀损坏；应结合其他问题和可信记录判断。输出仅含上传编号、状态、有效大小、偏移和固定问题类别，不含账号、摘要、原文或路径，但编号与大小仍需保护。`nextAfter` 非空时用 `--after <nextAfter>` 继续，并保持整个分页期间停写。诊断跳过过期、放弃和回收中的上传，不代表已清理或跨库一致；不适用于带恢复锁的目录或直接读取历史备份。定位后须核实可信素材，修复源实例并在新目录重备份，不能靠改写偏移或摘要使检查通过。

这些检查也用于核验旧备份；旧工具生成但缺少可用上传文件或文件损坏的备份会被拒绝恢复。出现此情况应寻找完整备份或可信原素材，不能通过删除保护标记绕过检查。

主动放弃但尚未完成清理的上传会标记为 `DISCARDING`：文件可以仍存在，也可以已经删除。备份允许这两种状态；恢复核验完成后，执行器会继续重试清理，不能把该上传作为可续传素材使用。升级到支持该状态的版本前必须停止旧版 API 和执行器；旧版不认识这一状态，不能与新版混跑。旧版曾在删除文件后异常退出而残留的 `OPEN` 记录没有放弃意图，仍须人工核实，工具不能自动将其当作已放弃。

## 独立核验和恢复

1. 停止任何可能修改备份目录的程序，使用独立保存的编号与摘要核验备份。核验和复制不是原子快照，期间不得改动备份目录。示例中的值必须来自可信记录：

   ```powershell
   $backupId = '<独立记录的 backupId>'
   $manifestHash = '<独立记录的 manifestSha256>'
   .venv/Scripts/python workers/media/backup_admin.py verify $backup --backup-id $backupId --manifest-sha256 $manifestHash --instance-id $env:CUTFLOW_INSTANCE_ID
   ```

   如果旧备份因 `BACKUP_JOB_OWNERSHIP_MISMATCH` 被拒绝，而原实例已不可用，可在持续停止所有可能改写该备份的程序后，只读定位备份内的问题：

   ```powershell
   .venv/Scripts/python workers/media/backup_admin.py diagnose-backup-job-ownership $backup --backup-id $backupId --manifest-sha256 $manifestHash --instance-id $env:CUTFLOW_INSTANCE_ID --confirm-offline --limit 50
   ```

   编号和摘要仍须来自独立可信记录。命令读取前后检查清单、文件、组件身份及数据库完整性，分页结果包含任务及目标编号，须保护报告；`nextAfter` 非空时用 `--after <nextAfter>` 继续。`OWNER_MISMATCH` 表示现存目标归属冲突，缺失或无法识别的引用需要人工判断。诊断不验证全部业务关系、不修改备份，也不允许恢复冲突备份；请从可信记录调查并寻找一致来源。没有独立锚点、备份未完成或文件不匹配时应保留现场，不要自行推导锚点。前后检查不能替代持续停写，也不能防御恶意并发修改。

2. 恢复到尚不存在、且不在原实例数据目录中的新目录；工具拒绝覆盖现有目录及与备份目录重叠的目标，但无法自动知道所有原实例路径，需由操作者核对：

   ```powershell
   $destination = Join-Path $env:LOCALAPPDATA 'CutFlowRecovered-001'
   $restore = .venv/Scripts/python workers/media/backup_admin.py restore $backup $destination --backup-id $backupId --manifest-sha256 $manifestHash --instance-id $env:CUTFLOW_INSTANCE_ID --confirm | ConvertFrom-Json
   if (-not $restore.restoredManifestSha256) { throw '恢复未完成，请检查输出' }
   ```

   对无认证库的备份，恢复时也必须明确传入 `--confirm-no-auth`。工具在复制与重验后为**每次恢复**生成独立的 `recoveryId`，写入全部恢复组件，并返回该编号、`restoredManifestSha256` 和 `awaiting_verification` 状态。同一个备份恢复两次也会产生不同批次。将这两个值和原始备份记录一起保存在恢复目录之外；此时恢复目录仍被锁定，服务无法启动。
3. **启动任何写入者之前**，使用独立记录的恢复摘要检查整个恢复目录：

   ```powershell
   $recoveryId = '<独立记录的 recoveryId>'
   $restoredHash = '<独立记录的 restoredManifestSha256>'
   .venv/Scripts/python workers/media/backup_admin.py verify-restored $destination --backup-id $backupId --recovery-id $recoveryId --instance-id $env:CUTFLOW_INSTANCE_ID --restored-manifest-sha256 $restoredHash --confirm-offline
   ```

   此检查包括恢复后数据库、素材文件和目录中的其他文件；单独替换其中一个文件也会被发现。全部检查通过后命令才移除恢复锁定标记，允许服务启动；失败时保留标记。服务正常运行后数据库和文件会改变，旧的恢复摘要将不再适用；此时应创建新的一致性备份，不能把旧摘要当作实时状态检查。

   如果核验因 `BACKUP_JOB_OWNERSHIP_MISMATCH` 受阻，且已独立保存本次恢复编号和摘要，可在目录仍处于 `awaiting-verification` 锁定状态、所有写入者仍已停止时只读定位：

   ```powershell
   .venv/Scripts/python workers/media/backup_admin.py diagnose-restored-job-ownership $destination --backup-id $backupId --instance-id $env:CUTFLOW_INSTANCE_ID --recovery-id $recoveryId --restored-manifest-sha256 $restoredHash --confirm-offline --limit 50
   ```

   命令前后校验恢复清单、文件、组件身份和数据库完整性，按任务分页返回与源实例诊断相同的脱敏问题；`nextAfter` 非空时用 `--after <nextAfter>` 继续。报告包含敏感的任务及目标编号，必须保护。它不会运行任务或移除锁，结果不等于恢复核验通过；请基于可信记录调查来源，并从已修正来源生成新备份、恢复到新目录。若锁为 `incomplete`、没有独立回执或文件不匹配，保留现场并从可信备份恢复到另一个新目录，不要重建锚点或移除标记。诊断前后检查不能替代持续停写，也不能排除恶意并发篡改。
4. 先核对账号状态、权限、被撤销的访问及备份时间之后的删除请求，再从可信记录设置 `CUTFLOW_INSTANCE_ID` 和 `CUTFLOW_RECOVERY_ID=$recoveryId`，把 API 和执行器的各路径指向新目录，并用 `instance_admin.py check --expected-id <实例编号> --expected-recovery-id <恢复编号>` 检查。完整恢复组件若来自不同恢复批次，或预期恢复编号缺失/不匹配，会被拒绝。不要将预期编号从待检查目录自动反推。

恢复会取消快照中 `QUEUED` 和 `RUNNING` 的任务，避免旧机器绝对路径被执行；这些任务通常应在新实例重新创建。未确认退出记录会保留，不能仅因恢复就确认原进程或后代已停止。包含认证库时会撤销旧会话、使未使用邀请码失效；检查账号状态后由管理员重新签发。账号停用、删除、权限变更和素材删除都可能因恢复旧快照而回滚，必须人工对照可信记录。无认证库的实例仍无访问控制。

新的恢复批次会记录该备份是否包含账号库。若原备份包含账号库，API 启动时必须配置该恢复批次的 `CUTFLOW_AUTH_DB`；漏配或运行时账号库不可用会拒绝服务，不会退回无认证模式。再次备份该恢复实例时也必须包含账号库。

旧版恢复批次没有这一认证策略：配置原账号库时可以继续使用；若没有配置账号库，API 会保守拒绝，因为无法判断原备份是否需要认证。对经管理员独立确认确实无认证的旧实例，可在停写后使用其原实例编号和恢复编号，按上面的备份命令明确传入 `--confirm-no-auth`，再完整恢复到新目录并核验；新恢复批次会记录无认证状态。无法确认原认证配置时，应保留现场并找回一致的账号库，不能仅为启动而声明无认证。旧版已完成但仍等待校验的恢复可继续使用其独立摘要执行 `verify-restored`；之后仍适用上述认证策略。

当前没有把一个全新、无恢复批次的账号库直接追加到已恢复实例的自动迁移工具；无认证实例若以后需要启用认证，应单独规划受控迁移，不要手工改写批次标识。若恢复后某个组件丢失，应重新将整套备份恢复到新目录并重新核验，不能把另一次恢复的单个组件直接拼入。

## 中断及边界

恢复中断时，目标目录会保留 `.cutflow-restore-incomplete`；API、执行器和实例检查会拒绝使用该目录。工具不会覆盖或自动删除它，管理员应保留现场、独立核对目标路径，并使用原备份和独立锚点恢复到另一新目录。备份或恢复若在完成写入后、输出编号或摘要前异常退出，因没有独立收到锚点，不应从该目录重新推导并宣称已验证；保留现场并重新执行到新目录。

如果已经独立保存恢复编号和恢复摘要，而 `verify-restored` 在移除锁定标记后、返回结果前中断，只要仍未启动写入者，可以使用相同锚点重新执行该命令；它会重新检查完整目录并返回验证结果，不需要覆盖目标。

不同恢复批次的完整数据库或目录混用会被运行时标识检查发现；清单核验还可发现启动前单个文件被替换。直接复制整个已恢复目录会复制同一个恢复编号，两份副本独立使用后仍无法仅凭标识区分；需要独立副本时，应从备份分别执行恢复，让工具为每次恢复生成新编号。手工复制未标记旧副本、只替换目录内容而不替换标识、或运行后篡改数据，也不能仅靠批次标识自动识别。所有检查依赖可信锚点与停写约定，不提供防恶意本地写入、跨库原子事务、断电持久化或物理擦除证明。
