# 剪序 CutFlow · 自动剪辑 Agent

[English](README.en.md)

本机清理受阻时，可按 [恢复指引](docs/cleanup-recovery-runbook.md) 定位未确认执行，并通过标准输入提供确认令牌，避免将令牌放入命令参数。

清理关联不一致时，管理员可使用项目范围只读诊断定位固定原因；诊断不确认进程退出，也不会自动修复或删除数据。

停写后还可分页定位损坏任务和未确认孤儿执行；此类异常会保守暂停清理，可能影响其他账号的清理进度。升级前须停止旧版 API 和执行器，详情见恢复指引。

剪序帮助创作者从中文口播视频中找到连续片段，检查原文、调整字幕和画幅，预览后导出竖屏视频。当前是**仅供本机开发验证的原型**；产品范围与三轮规划审计见 [文档导航](docs/README.md)。

## 目前可以做什么

- 选片后显示文件大小和可读取的时长，立即检查 1 GiB 大小上限；上传中断后重选同一文件，可从服务端确认的偏移继续。续传记录按账号分开，浏览器存储不可用时本页仍可重试，但刷新后可能无法恢复。
- 输入带时间码的逐句稿，或配置本地 faster-whisper 模型后创建后台转写任务。转写会把必含词和主题作为 `hotwords` 提示传入以提高命中机会（异常或病态重复时自动回退一次无热词解码）。按主题、目标时长和可选必含原话查找候选，也可手选连续句子。自动转写出现明显重复时提示回听核对，不改写原文；手动编辑后的内容不会自动重新检测。
- 选段查找会反馈进行中和候选数量；选择候选或手选后焦点进入片段编辑区，取消覆盖确认会保留当前编辑。最多可将 3 个候选“加入对比”，并排比较范围、时长、必含原话字面命中预览与逐句原文，并支持单候选回听或单播放器顺序连播（依次播放各候选切点内音频，避免多路声音叠音）。
- 必含词未准确命中时，可显示最多三条有一处字符差异的原文作为回听线索；手选时预先检查所选原文，保存仍由服务端重新校验。字幕修改和相似线索不会放宽必含词约束。
- 完整主题未逐字出现时，候选可使用原文中的部分主题线索，并列出命中词及回听提醒；原文中分别标注主题命中、主题线索和必含原话。这只是字面匹配，仍需人工核对。
- 已保存项目可更新主题、目标时长和必含原话并复用原片与转写；未提交的目标修改在收起或离开时提示，处理后才能修改转写；确认更新后，持有旧目标的页面不能继续保存、生成样片或导出。浏览器不保证崩溃或强制关闭时提供离开提示。
- 编辑字幕、首尾句、画面构图、字幕样式预设（标准白字 `standard`、醒目加粗 `bold`、轻量小字 `minimal`）和字面关键词高亮（最多 20 词，每词 1–20 字），实时查看片段时长；保存时会提醒不在片段范围内的字幕修改。样式与高亮随版本文档保存、还原和读取（旧版无样式字段的文档按 `standard` 无高亮兼容），不影响外置 SRT 纯文本内容。在版本历史里可先任意选择两个版本对比片段范围、时长、构图、字幕样式、关键词高亮和逐句字幕差异（字幕时间按片内相对秒数显示），也可以把一侧选为“当前草稿（未保存）”与任意已保存版本对比，面板会列出尚未保存的字幕改动及选段范围外不会保存的修改；并直接下载任一对比版本的 SRT 字幕（不修改当前编辑）；还原为新版本仍会弹出确认，存在未保存字幕/选段或目标修改时明确提示会被替换。渲染时字幕会按估算宽度换行（高亮以暖金色内联颜色标签叠加，用户原文中的 ASS 控制序列始终转义），长字幕可能缩小字号，仍需检查样片；旧版渲染配置生成的样片须重新生成后才能确认导出。可将同一目标的历史版本还原为新版本。生成 540×960 样片，确认版本、时长和到期时间后导出 1080×1920、30 fps 的 MP4，并在页面回看或下载成片；也可直接下载当前已保存版本的外置 SRT 字幕（与硬字幕同源，含字幕修改）。
- 从本地项目列表打开历史项目，或按最近一次明确操作恢复项目或分析任务；也可用 `?project=<项目编号>` / `?analysis=<任务编号>` 查询参数或 `/p/<项目编号>` / `/analysis/<任务编号>` 路径别名打开指定记录。可点击候选时间码定位，或回听前后各一句。更换素材、读取项目或载入分析结果会提示可能丢失的编辑及结果未知的请求；未保存输入不会随刷新恢复。恢复的分析结果或已有编辑时完成的结果须由用户主动载入，有现存内容时还需确认；空白且未改动的页面可自动载入。
- 在本地项目列表二次确认后撤销项目访问并提交清理，查看“清理中”或“残留待核验”状态；若观察到任务尚未确认退出会显示等待提示。这不表示所有副本已被清除。
- 新项目创建 7 天后撤销访问并进入清理，列表显示到期时间；升级前的旧项目不会被自动纳入此策略。
- 查看分析、样片和导出任务的处理阶段、已耗时、尝试历史与阶段时间线，可取消或重试失败及已取消的任务；导出重试需要再次确认样片。刷新后阶段可恢复，取消后迟到的处理结果不会发布。
- 当前页面遇到提交结果未知时可重试原请求；同版本样片和成片会复用有效任务，旧渲染执行尚未确认退出时会提示等待。创建项目、保存、还原和更新目标会先在当前标签页按账号写入并回读验证恢复线索，再提交请求；刷新后可主动核对结果，其他操作的请求键不跨刷新保存。
- 从浏览器前进/后退缓存（bfcache）恢复页面时，先用恢复核验层遮挡工作区，确认当前会话账号及已打开项目仍可访问后再展示；会话和项目未变时保留未保存的字幕与目标编辑，核验失败可重试且不会把网络错误当作删除，项目已删除或账号已切换时按安全规则清除或重载。
- 高清导出确认前展示当前**已保存版本**的完整硬字幕预览表（行号、片内起止秒与时长、字数、完整文本及长字幕缩字换行/阅读时长偏短预警），汇总预警行数并写入确认弹窗；预览表只读取服务端已保存字幕，不包含本地未保存草稿。

素材限制：MP4/MOV、H.264 视频和 AAC 音频各一条轨道、1–20 分钟、不超过 1 GiB、尺寸不超过 1920×1080（支持横竖屏），已标识的 HDR 不支持。系统只接受有权处理的素材。导入因编码（如 HEVC/H.265）、HDR、尺寸超限或体积超限被拒时，接口会在 `422 detail` 返回本地 FFmpeg 一键转码命令（macOS/Linux、PowerShell 两种格式及参数数组，只使用 `input.mp4`/`cutflow-input.mp4` 占位文件名、不泄露服务端路径），H5 显示可切换与复制的命令框，用户在自己电脑转码后重新上传；服务端不执行自动转码，时长超限或轨道数不符不给出命令。

恢复到旧渲染配置的成片时，只要文件仍可访问，页面会标明旧配置并允许查看和下载；旧样片不能用于确认当前配置的导出。项目恢复只显示当前关联任务，不提供完整历史成片列表。混部与字幕一致性检查范围见 [渲染交付自查](docs/audits/10-render-delivery.md)。

## 本机启动

需要 Python 3、Node.js、FFmpeg 和 ffprobe；渲染需要 FFmpeg 包含 libx264 与 libass。以下示例使用 Windows PowerShell，在仓库根目录执行。数据保存在当前用户本地目录，并非仓库文件。

```powershell
python -m venv .venv
.venv/Scripts/python -m pip install -r apps/api/requirements.txt
$work = Join-Path $env:LOCALAPPDATA 'CutFlowDev'
New-Item -ItemType Directory -Force -Path $work | Out-Null
# 仅首次创建实例时初始化产物目录；恢复已有实例时先核实原路径
New-Item -ItemType Directory -Force -Path (Join-Path $work 'artifacts') | Out-Null
$env:CUTFLOW_LOCAL_DB = Join-Path $work 'projects.sqlite'
$env:CUTFLOW_JOBS_DB = Join-Path $work 'jobs.sqlite'
$env:CUTFLOW_UPLOAD_DIR = Join-Path $work 'uploads'
$env:CUTFLOW_ARTIFACT_DIR = Join-Path $work 'artifacts'
# 可选：启用邀请会话与按账号过滤资源；不设置时为无认证本机模式
$env:CUTFLOW_AUTH_DB = Join-Path $work 'auth.sqlite'
# 仅首次创建全新实例时运行；已有数据请按下方迁移指引绑定
$created = .venv/Scripts/python workers/media/instance_admin.py create --projects $env:CUTFLOW_LOCAL_DB --jobs $env:CUTFLOW_JOBS_DB --uploads $env:CUTFLOW_UPLOAD_DIR --artifacts $env:CUTFLOW_ARTIFACT_DIR --auth $env:CUTFLOW_AUTH_DB --confirm | ConvertFrom-Json
if (-not $created.instanceId) { throw '实例创建失败，请检查输出' }
$env:CUTFLOW_INSTANCE_ID = $created.instanceId
# 将这个编号保存在独立于数据目录的可信配置中，后续启动时从该配置设置 CUTFLOW_INSTANCE_ID
.venv/Scripts/python -m uvicorn apps.api.main:app --host 127.0.0.1 --port 8000
```

升级已有实例时，先停止 API 和所有执行器，备份数据库及目录，并独立核实这些路径确属同一实例；使用上述命令将 `create` 改成 `bind`，将返回编号保存在数据目录外，再用 `check --expected-id <已保存的编号>` 检查。不使用账号时省略 `--auth`。缺失、未绑定或不一致的组件会阻止启动；绑定不会自动覆盖已有标识。中断恢复、备份和限制见 [实例归属与恢复指引](docs/instance-identity-runbook.md)。

本机一致性备份和恢复可使用 `workers/media/backup_admin.py` 的 `create`、`verify`、`restore` 和 `verify-restored`。备份前必须独立确认所有写入者及其后代已停止；备份编号和清单摘要须保存在备份目录之外。恢复到新目录后还需核验恢复清单，并设置 `CUTFLOW_RECOVERY_ID`。完整命令、旧任务与账号处理见 [一致性备份与恢复](docs/consistent-backup-restore.md)。

备份和恢复核验会拒绝任务与其引用的现存项目或素材所有者不一致的记录；目标已删除或引用无法识别时，此检查无法确认归属。旧备份可能因此被拒绝，处理步骤见恢复指引。

停写后可用 `backup_admin.py diagnose-job-ownership` 只读、分页定位任务关联冲突和无法核验的引用；结果不包含账号或转写，但包含任务与目标编号。命令和限制见恢复指引。

新上传的已提交前缀带分段完整性证据，备份与恢复时会检查；旧版已有前缀无法追认，命令结果会统计未核验数量和字节。上传内容或证据异常时页面保留临时文件供核查，但会话到期后的清理仍会执行。升级前须停止旧版 API 和执行器，不能混跑。

上传文件缺失或损坏时，停写后可用 `backup_admin.py diagnose-upload-integrity` 只读定位源实例问题；续传不会重建缺失的已提交文件。命令和隐私边界见恢复指引。

恢复目录尚在待核验锁定状态时，可使用独立恢复回执通过 `diagnose-restored-job-ownership` 只读诊断；该命令不会解锁，需持续停写并保护报告中的编号。

旧备份若因任务归属冲突而无法恢复，可凭独立备份锚点使用 `diagnose-backup-job-ownership` 只读定位；诊断不允许恢复冲突备份。

认证实例的恢复批次要求配置同批次账号库；漏配时 API 拒绝启动，避免退回无认证模式。旧恢复批次的认证状态无法自动确认，兼容与迁移步骤见上述指引。

渲染升级前已提交但响应丢失的任务重试，可以用原请求键和确认内容找回原后继；该重放不会新建导出。要使用新渲染版本，失败的旧后继可再次重试，新的导出仍需确认当前版本样片。版本与历史请求的限制见 [任务重试说明](docs/job-retry-implementation.md)。

H5 通过 API 发出的业务请求绑定页面当前账号；若会话在其他位置切换，服务端会在执行前拒绝不匹配的请求，页面随后重载。浏览器直接发出的媒体和下载请求仍依靠认证与归属检查。请同时更新 API 和 H5，并确保反向代理保留 `X-Cutflow-Expected-Account` 和 `X-Cutflow-Session-Changed`；旧客户端和旧 API 不具备该保护。

项目操作的结果核对仅在本标签页按账号保存请求键、操作类型和必要的项目编号，不保存转写或请求正文。结果未知不代表失败，页面不会自动重放；存储被清除或浏览器被强制终止时仍可能丢失线索。若当前存储不可读、写入后回读不一致、写入失败或已达 50 条线索上限，页面会在提交前阻止创建、保存、还原和更新目标，并保留已有线索和编辑。请同时升级 API 和 H5，详情见 [恢复计划](docs/project-request-recovery-plan.md) 与 [持久化保护](docs/h5-project-request-persistence-plan.md)。

在第二个终端、同一仓库根目录启动任务执行器：

```powershell
$work = Join-Path $env:LOCALAPPDATA 'CutFlowDev'
# 从独立保存的可信配置设置该编号；不要从待检查的数据目录重新推导
$env:CUTFLOW_INSTANCE_ID = '<已保存的实例编号>'
.venv/Scripts/python workers/media/local_worker.py (Join-Path $work 'jobs.sqlite') --watch --artifacts (Join-Path $work 'artifacts') --uploads (Join-Path $work 'uploads') --projects (Join-Path $work 'projects.sqlite')
```

在第三个终端启动页面：

```powershell
cd apps/h5
npm install
npm run dev
```

打开 Vite 显示的本地地址。API 文档在 `http://127.0.0.1:8000/docs`。上传并手工输入带时间码的转写后，可以创建项目、保存片段、生成样片和导出；执行器必须持续运行。项目和转写保存于 SQLite，媒体保存在上述本地目录。配置 `--uploads` 后，执行器启动时及运行期间每 15 分钟清理超过 24 小时的未完成上传；执行器停止时不执行清理，已完成素材不在此清理范围内。文件占用或标识异常的会话会保留，其他过期会话仍可清理。

主动放弃的未完成上传会先关闭，再删除临时文件；文件占用时执行器会重试清理，用户也可重试删除。升级此功能前须停止旧版 API 和执行器，新旧版本不能混跑。已有旧版缺失文件的上传记录需人工核实，详见 [恢复计划](docs/upload-discard-recovery-plan.md)。

续传前会核对服务器记录的文件摘要和大小；请同时升级 API 与 H5，旧 API 无摘要时页面会拒绝盲目续传。旧版未分账号的浏览器记录不会自动删除，可能包含文件摘要和上传编号；清除浏览器站点数据也会移除其他未完成上传的恢复线索。

新版 H5 会请求加入同账号、相同文件且仍在进行中的上传，减少多标签页重复创建；偏移竞争时会读取服务端进度。共用时在一个标签页放弃上传会关闭同一会话，其他标签页需重新开始。完成后再次上传仍可创建新素材；旧客户端和不同实例不会参与协调。

配置 `--artifacts` 后，新任务的分析中间文件、渲染字幕和成片暂存在该私有目录。执行器启动时及运行期间定期回收可识别的失效任务文件，保留有效租约使用的文件及已登记成片。未知文件、旧版未标记的临时目录和无法确认归属的内容不会自动删除；被占用的文件会在下次清理时重试。该机制不替代项目删除或完整的数据到期清理。

确认旧版无任务标识临时目录已不再被使用后，可用本机运维命令查看并用名称显式删除；默认仅允许删除超过 24 小时、结构符合已知旧版布局且非链接的目录：

```powershell
.venv/Scripts/python workers/media/artifact_admin.py (Join-Path $work 'artifacts') list
.venv/Scripts/python workers/media/artifact_admin.py (Join-Path $work 'artifacts') remove '.cutflow-render-旧目录名' --projects-db (Join-Path $work 'projects.sqlite') --confirm
```

清理后可核验已知本地残留，并在确认 API 与执行器均已停止写入后压缩 SQLite 数据库；核验只覆盖已知记录、可识别文件和 `-wal`/`-shm`/`-journal` 侧车文件，不代表备份或物理介质已清除：

```powershell
.venv/Scripts/python workers/media/storage_admin.py verify-project (Join-Path $work 'projects.sqlite') '项目编号' --jobs-db (Join-Path $work 'jobs.sqlite') --uploads-db (Join-Path $work 'uploads/uploads.sqlite') --artifacts (Join-Path $work 'artifacts') --require-clear
.venv/Scripts/python workers/media/storage_admin.py compact (Join-Path $work 'projects.sqlite') (Join-Path $work 'jobs.sqlite') (Join-Path $work 'uploads/uploads.sqlite') --confirm
```

`verify-project` 的 `knownDataCleared` 为三态：`false` 表示发现残留，`null` 表示检查不完整或归属无法确认，`true` 表示提供的范围内支持的检查均完成且未发现已知残留。新清理项目在清理事务中保留项目与素材的最小关联 30 天，核验自动读取；旧记录、过期或损坏的关联仍无法确认。`checkedDataClear` 仅针对已检查范围；查看 `unverifiedChecks` 和共享素材活动引用。`--require-clear` 仅在结果为 `true` 时返回零。实例标识不一致或缺失时不能返回 `true`；停止写入并核实提供范围仍是运维责任，标识不能检测同一实例的旧备份或恶意篡改，亦不证明物理擦除。

关联记录包含项目和素材编号，属于敏感本机元数据，应限制项目数据库及备份的访问。执行器运行时清除过期记录，停止时不会自动清除；读取不会延长保留期，数据库日志和备份可能继续包含旧记录。账号接口不返回该关联，清理回执仍为 `RESIDUAL_REVIEW`。

可用只读任务报表汇总任务类型、状态、阶段、耗时分布和脱敏失败原因，不输出素材、原话、字幕或内部路径：

```powershell
.venv/Scripts/python workers/media/job_report.py (Join-Path $work 'jobs.sqlite') --since-hours 24
```

可用只读清理报表汇总待删除项目、清理/残留核验状态、最老等待时间和已知阻塞原因：

```powershell
.venv/Scripts/python workers/media/cleanup_report.py (Join-Path $work 'projects.sqlite') --jobs-db (Join-Path $work 'jobs.sqlite')
```

清理受阻时，页面和报表可显示执行器最近一次脱敏观察及时间；该快照可能过时，未显示也不代表正常。配置缺失、异常退出、归属冲突及文件受阻的安全排查和恢复步骤见 [本机清理恢复指引](docs/cleanup-recovery-runbook.md)。

配置与 API 相同的 `--projects`、`--uploads` 和 `--artifacts` 后，执行器会处理内部待删除项目：等待相关执行退出，清理可识别的任务产物和数据库内容，并在原片不再被活动项目引用时回收原片及相关分析结果。异常退出无法确认、文件占用或归属不明时会保留待处理状态。清理时保留的最小化创建请求键摘要在 30 天后由执行器清理。删除入口已开放，但由于旧版临时文件、数据库日志及备份等残留尚未完全验证，清理回执保持“残留待核验”（`RESIDUAL_REVIEW`），不代表已完成物理擦除。

可用只读成本报表按项目汇总各类型任务的执行次数与净执行秒数（不含排队等待，含失败与重试）以及已识别的原片和产物字节数；共享原片字节数单独汇总避免重复计入总消耗，不输出主题、原话或文件路径：

```powershell
.venv/Scripts/python workers/media/project_cost_report.py (Join-Path $work 'projects.sqlite') --jobs-db (Join-Path $work 'jobs.sqlite') --uploads-dir (Join-Path $work 'uploads') --artifacts-dir (Join-Path $work 'artifacts')
```

若待清理项目因异常退出而一直提示存在未确认执行，可在确认对应任务进程及其所有子进程已经停止后，使用本机运维命令查看并用任务编号与执行令牌显式确认。命令不检查操作系统进程状态，存在活跃租约时会拒绝，也不会自动解锁；输出包含内部令牌，不要分享或记录到日志：

```powershell
.venv/Scripts/python workers/media/execution_admin.py (Join-Path $work 'jobs.sqlite') list
.venv/Scripts/python workers/media/execution_admin.py (Join-Path $work 'jobs.sqlite') list-project (Join-Path $work 'projects.sqlite') '项目编号'
.venv/Scripts/python workers/media/execution_admin.py (Join-Path $work 'jobs.sqlite') confirm-stopped '任务编号' '执行令牌' --projects-db (Join-Path $work 'projects.sqlite')
```

新项目的七天期限从创建时开始计算；到期后的新请求会拒绝访问，执行器启动及定期扫描时会推进清理。执行器停止期间不会处理文件；传输中的媒体会在后续数据块发送前重新检查访问状态，撤销后会中断响应，但无法撤回已发送或缓冲的数据。升级前创建的项目默认不自动到期，可在列表中查看提示并手动提交清理。

### 可选：本机账号管理

启用认证后，在仓库根目录使用与 API 相同的认证数据库。`init` 仅在创建或初始化数据库时使用；其他命令要求数据库已经存在，避免误用路径时静默创建空库。

```powershell
$authDb = Join-Path $env:LOCALAPPDATA 'CutFlowDev/auth.sqlite'
.venv/Scripts/python -m apps.api.auth_admin --db $authDb init
.venv/Scripts/python -m apps.api.auth_admin --db $authDb create-account
# 用上一步输出的账号 ID 替换以下示例
.venv/Scripts/python -m apps.api.auth_admin --db $authDb issue-invitation '<账号ID>'
.venv/Scripts/python -m apps.api.auth_admin --db $authDb revoke-invitations '<账号ID>'
.venv/Scripts/python -m apps.api.auth_admin --db $authDb deactivate-account '<账号ID>'
.venv/Scripts/python -m apps.api.auth_admin --db $authDb purge-sessions
.venv/Scripts/python -m apps.api.auth_admin --db $authDb audit-events --limit 100
```

签发命令只在标准输出显示一次邀请码，默认 24 小时有效，可用 `--ttl` 设置 1 秒至 7 天；请通过可信渠道交付，不要记录到日志、URL 或共享终端。重新登录需要为原账号签发新邀请码。撤销会使该账号所有未使用的邀请码失效，但不影响已创建的会话；停用账号会使其会话失效，且不能再签发邀请码。登录在认证数据库内共享固定时间窗口，累计 10 次无效邀请码后最多暂停 5 分钟，同一来源累计 3 次后也会暂停；来源仅以摘要记录，窗口到期后可重试，已有会话不受影响。默认按直连来源计数；仅当直连来源位于 `CUTFLOW_TRUSTED_PROXIES`（逗号分隔 IP/CIDR）时，才解析受信代理写入的 `X-Forwarded-For`，反向代理部署示例见 [infra/README.md](infra/README.md)。可用 `audit-events` 读取最近的本机认证事件，不包含邀请码或会话令牌。`purge-sessions` 可删除已撤销或已过期的会话记录。审计保存在认证库中，不自动过期，需保护数据库和备份；它没有操作者身份、防篡改或集中告警，尚不能替代生产审计。该工具仅适用于受信任本机，尚无自助账号恢复。

### 可选：候选模型重排

先自行准备并运行兼容 Ollama 的模型服务和已安装的模型。在启动 API 和执行器的**两个终端分别**设置，例如：

```powershell
$env:CUTFLOW_RERANK_MODEL = '本机已安装的模型名'
$env:CUTFLOW_RERANK_PORT = '11434'
```

页面会显示默认未勾选的授权选项；只有勾选后才向 `127.0.0.1` 的服务发送候选原文及前后文。请自行确认该服务和模型不会转发到外部；拒绝显式 `:cloud` 和 `-cloud` 模型名不能证明服务一定离线。模型只能重排规则筛出的最多 8 个合法窗口；这些窗口按时间重叠度去重，不足两个时不调用模型。模型无法新增切点或放宽必含原话。无配置、超时或输出不合法时最多重试一次并回退规则。每次调用最多等待约 8 秒，取消可能等待当前调用结束；模型服务是否停止推理取决于该服务。仓库不分发重排模型，当前仅用模拟服务验证协议，真实模型的质量和时延尚未评估。

### 可选：本地语音识别

```powershell
.venv/Scripts/python -m pip install -r workers/media/requirements-asr.txt
```

另外准备本地 faster-whisper/CTranslate2 格式的模型目录，在启动 API 的同一终端设置 `$env:CUTFLOW_MODEL_DIR = '模型目录的绝对路径'`，再启动 API。执行器和 API 使用同一个 Python 环境，并能访问该目录。模型不随仓库分发；请自行检查模型许可。未配置模型时仍可使用手工转写。实际识别质量和耗时需使用目标机器及授权语音素材验证。

## 验证

```powershell
.venv/Scripts/python -m unittest discover -s tests -v
cd apps/h5
npm run build
```

自动测试包含合成媒体、上传、任务和渲染回归；语音识别集成测试使用模拟转写。真实模型已在一段合成中文语音上运行，识别出现错字，详见 [本地验证记录](docs/asr-local-verification.md)；重复转写提示已用真实模型和公开语音冒烟复核，见 [真实语音验证记录](docs/real-speech-verification.md)，两者均不能证明真实素材识别质量。双分辨率时间映射、旋转和可变帧率的合成检查见 [媒体验证记录](docs/media-sync-verification.md)。移动真机、其他音画时间戳组合、完整字幕视觉质量和真实素材仍需按 [验收计划](docs/07-delivery.md) 验证。

窄屏布局和字幕视口的桌面模拟检查及限制见 [移动端适配自查](docs/audits/07-mobile-review.md)；这些模拟不替代手机真机验证。

可选运行双账号媒体闭环冒烟测试（使用合成视频、手工转写和真实 FFmpeg，无需语音模型）：

```powershell
.venv/Scripts/python tests/e2e/owned_media_smoke.py
```

测试使用临时目录，验证上传、候选、预览、导出、账号隔离及已知文件清理；`RESIDUAL_REVIEW` 仍不代表所有副本已清除。

若当前 Python 环境已安装 Playwright 与 Chromium，可选运行 H5 深链/状态浏览器冒烟检查（会使用本机 8000 端口启动临时 API 和随机端口的 Vite，验证深链归一化、第 2 次尝试与耗时、三种渲染版本不一致提示、外置 SRT 下载、字幕样式/高亮校验及 HEVC 拒绝后的 FFmpeg 转码指引展示）：

```powershell
python tests/e2e/h5_deep_link_smoke.py
```

准备好符合要求的测试视频和模型后，可选运行真实模型闭环冒烟测试：

```powershell
.venv/Scripts/python tests/e2e/real_model_smoke.py --video '测试视频.mp4' --model '模型目录' --topic '转写中出现的主题'
```

命令在临时目录执行上传、分析、选段、预览和导出，完成后清理测试数据；主题需要与实际识别出的原文逐字匹配，否则可能没有候选。仅需检查无候选素材的真实模型分析结果时可加 `--analysis-only`，验证静音负例可使用 `--expect-no-speech`。该检查不能代替人工质量验收。

可用 `tests/evaluation/cer.py` 和 `cer_batch.py` 在本机计算单样本或多样本字错率；参考稿应事先按统一规范整理，工具不会自动转换繁简体。命令、失败处理和样例见 [评测工具说明](docs/asr-evaluation.md)。

针对验收计划中依赖外部条件的项目，另备有本机离线评测、证据核验与原型脚手架工具（`tests/evaluation/` 下 `blind_eval.py`、`candidate_eval.py`、`device_acceptance.py`、`anchor_bench.py`、`pause_trim.py`、`boundary_eval.py`、`latency_bench.py`、`human_metrics.py`），用于双人盲评打包/裁决计分、选段与重排机械代理对照、T01–T13 证据包完整性与 SHA-256 核验、闪帧/音频脉冲/字幕锚点与 T11 旋转/VFR/原始音画偏移核对、模型常驻且禁用复用的 20 次耗时基准、句界绝对误差中位数与 P95、5 人配对人工节省与 8 阶段耗时分解，以及离线半自动去停顿建议确认。**这些工具的自动化测试或合成负载实测通过不代表真机验收、20 条授权口播盲评或听感验收已通过**，命令、数据格式与边界见 [第三批评测与证据核验工具](docs/evaluation-toolkit.md)。

## 当前限制

未设置 `CUTFLOW_AUTH_DB` 时 API 没有登录、账号隔离或访问控制；设置后会启用邀请会话、CSRF 与同源校验并按账号过滤资源。邀请码通过本机管理命令签发和批量撤销，仍缺少用户自助恢复、账号维度与分布式限流、完整防篡改安全审计和跨库原子事务；已具备直连来源级固定窗口限流、`CUTFLOW_TRUSTED_PROXIES` 受信代理来源解析和 `infra/` 下的 HTTPS 反向代理示例，但仍需真实部署验证。绑定到本机、只用于可信测试数据，不能直接暴露到公网。转写与素材以明文保存在本地。已提供项目删除接口与 7 天到期清理（以及上传会话 24 小时过期清理），页面和接口会立即撤销访问并清理已知任务数据与可识别文件，但因 SQLite 空闲页/日志、备份和物理介质残留未完全证明，清理回执停留在 `RESIDUAL_REVIEW`，不能视为完整物理擦除。上传使用内部续传协议而非 tus；任务队列使用单机 SQLite 而非生产队列。取消会阻止旧结果发布；执行器发现取消或租约失效后会停止分析、渲染及校验子进程。未配置 `--artifacts` 的分析任务以及旧版本可能在强制终止后留下系统临时文件，自动回收仅在执行器运行时进行。转写默认将必含词和主题作为 `hotwords` 传给 faster-whisper（不叠加 `initial_prompt`），仅在识别报错或出现病态重复时回退一次无热词解码，不保证纠正所有专名错误。选段当前使用原文规则匹配，并非语义理解；相近线索仅针对规范化后 2–24 字符的字母数字词，最多扫描 5 万字符，结果可能无关或不完整。字幕过长时需要人工检查。内部字幕时间精度为 10 毫秒，裁切后不足 10 毫秒的字幕会被拒绝。外置 SRT 与当前保存版本的字幕修改一致，不包含未保存输入。当前渲染配置版本为 `portrait-v3`：在 `portrait-v2` 之后增加了字幕样式预设与关键词高亮，旧版 `portrait-v2` 样片/成片会被标记为版本不兼容，确认导出返回 `409 PREVIEW_VERSION_MISMATCH`，重试旧任务或新建样片会自动使用 `portrait-v3`；此前保存的无 `style`/`highlightWords` 字段版本文档按 `standard` 无高亮渲染。默认 `standard` 样式且无高亮时 ASS 与像素输出和 `portrait-v2` 保持一致（已用真实 FFmpeg 渲染帧比对验证），但不同渲染版本的产物仍按规则不复用。高亮按字面字符串匹配，不做语义判断，繁简体或同义词需用户自行列出。导入拒绝时的 FFmpeg 指引依赖用户本机安装 FFmpeg；HDR→SDR 滤镜链（`zscale` + `tonemap=hable`）要求用户的 FFmpeg 构建包含 zscale 与 tonemap（已在开发机官方构建实测输出通过 `inspect_metadata`，其他构建或极端 HDR 画面未逐一验证），命令不含转码进度和码率自适应保证。

| 路径 | 内容 |
| --- | --- |
| `apps/h5` | Vue 手机浏览器工作台 |
| `apps/api` | 本地 FastAPI、上传、项目和任务存储 |
| `packages/planner` | 规则选段和编辑校验 |
| `workers/media` | 探测、转写、渲染和执行器 |
| `tests` | 单元、媒体和接口回归测试（含 `tests/evaluation/` 离线评测工具） |
| `docs` | 调研、规划、验收和三轮审计 |
