# 剪序 CutFlow · 自动剪辑 Agent

[English](README.en.md)

**把一段中文口播剪成一条能逐句核对的竖屏短片。** 在手机浏览器上传素材，用一句话描述要讲的内容，检查 Agent 选中的原话和切点，确认版本后导出。

> 项目处于 M0 可行性验证阶段。产品名、用户场景、技术栈和指标均为提案，完整应用尚未实现。

## 媒体处理验证

已添加本地媒体渲染原型，需要 Python 3、FFmpeg、ffprobe，以及包含 libx264 和 libass 的 FFmpeg 构建。准备含音频的视频后，在项目根目录执行：

```powershell
python workers/media/render.py input.mp4 workers/media/example-edit.json preview.mp4 --quality preview
python workers/media/render.py input.mp4 workers/media/example-edit.json export.mp4 --quality export
python -m unittest discover -s tests -v
```

剪辑清单采用原片毫秒时间，字幕在渲染时裁切并转换为成片时间。当前原型用于验证单段剪辑，尚未完成原始音画偏移、可变帧率、中文字体配置和人工字幕锚点的验收，也没有 H5、上传或语音识别服务。请勿用于处理未授权素材。

渲染器已有延迟音轨及截取音轨开始前区间的合成回归测试，后者验证输出包含完整时长的静音音轨。其他复杂音画起始时间、真实素材和精确字幕锚点仍需验证，暂不视为通过完整同步验收。

`workers/media/revision_render.py` 可将本地版本接口返回的版本 JSON 转换为渲染器输入，并生成样片或成片。例如 `.venv/Scripts/python workers/media/revision_render.py input.mp4 revision.json preview.mp4 --quality preview`。输出先经过流信息、帧率、时长和解码检查，再替换目标文件。调用方必须自行确认原片与版本对应，字幕视觉质量、素材归属及 H5 导出接口尚未验证或实现。

`workers/media/probe.py` 提供服务端素材探测函数，检查容量、容器、轨道、编码、时长、尺寸及常见 HDR 传递特征。当前实现要求恰好一条视频轨和一条音频轨，色彩信息缺失时无法确认素材一定为 SDR。探测器尚未连接上传接口。

`workers/media/transcribe.py` 提供 faster-whisper 本地模型适配，须另行安装 `workers/media/requirements-asr.txt` 并准备已经下载、许可合适的模型目录。输入须为已对齐原片时间零点的音频，调用方提供原片时长毫秒值。模型输出片段保持原始时间并验证范围，尚未进行逐词对齐、断句及与上传任务的连接。本仓库没有模型权重，当前自动测试使用模拟片段，尚未验证真实中文语音识别效果。

`workers/media/extract_audio.py` 提供转写前的音频提取函数，以容器起始时间为共同零点，输出 16 kHz 单声道 PCM，并为延迟开始的音轨补静音。合成的延迟音频测试已通过，真实素材、复杂时间戳以及成片渲染的音画同步仍需进一步验证。

`workers/media/analyze.py` 将探测、音频提取、本地转写和规则选段串联。安装转写依赖并准备本地模型后，可运行 `.venv/Scripts/python workers/media/analyze.py input.mp4 model-dir 窗边布光 result.json --keyword 阴天`。该命令同步执行并在临时目录处理音频，输出包含完整转写，应妥善保管。集成测试使用真实合成媒体与模拟转写，模型推理尚未实测，也尚未接入任务服务。

`packages/planner/planner.py` 提供独立的规则选段原型，接收带时间码的句子、主题和可选必含词，返回原文证据和最多三个候选。当前主题和关键词要求在单句原文中完整匹配，尚无中文分词、语义相似度、模型重排或自动转写。实际素材可能因为错字、同义表达或跨句表达而没有候选，仍需接入完整逐句手选流程。

## 本地规划接口

安装 Python 依赖后可在项目根目录启动本地原型。

```powershell
python -m venv .venv
.venv/Scripts/python -m pip install -r apps/api/requirements.txt
.venv/Scripts/python -m uvicorn apps.api.main:app --host 127.0.0.1 --port 8000
```

访问 `http://127.0.0.1:8000/docs` 可以提交主题、时长、必含词和带时间码的逐句转写，查看候选。该接口没有账号或权限控制，仅供本机开发验证，不应部署到公网或接收真实用户资料。安装依赖后使用 `.venv/Scripts/python -m unittest discover -s tests -v` 执行测试。

`POST /api/local/edit/validate` 可验证首尾句、必含词、字幕修订和画幅，并返回投影后的字幕。该接口当前只验证请求中的数据，不持久化版本，也不验证素材归属或并发冲突，不能当作正式保存接口。

本地开发接口 `POST /api/local/projects/{id}/previews` 可检查项目绑定的素材和当前版本后创建样片任务。启动执行器时指定 `--artifacts` 私有目录可处理样片任务，并通过 `CUTFLOW_ARTIFACT_DIR` 为 API 配置同一目录。成功任务可通过 `/api/local/jobs/{id}/media` 读取样片，H5 可提交任务并播放结果。桌面浏览器已使用合成视频和手工转写验证样片加载，真实语音及手机端仍待验证。崩溃时可能留下孤立文件，接口没有用户身份校验，仅用于本地开发。

本地 `POST /api/local/projects/{id}/exports` 要求用户确认并引用同一当前版本的已完成样片，执行器使用高清配置处理导出。同版活动或成功导出会复用任务。H5 已接入确认和下载入口，桌面浏览器已使用合成素材验证下载，真实素材和手机端尚未验收。

`apps/api/local_revisions.py` 提供 SQLite 版本存储原型，使用事务拒绝过期目标和并发版本覆盖。启动 API 前可在当前 PowerShell 会话设置 `$env:CUTFLOW_LOCAL_DB = '本地数据库绝对路径'`，启用 `/api/local/projects` 下的创建、保存和读取接口。保存需提供 `Idempotency-Key`。这些接口只供可信本地测试，尚无身份验证、素材归属、到期删除或正式 PostgreSQL 存储，数据库包含明文转写。

`apps/api/local_uploads.py` 提供单机分片存储原型，支持偏移校验、续传和完成时 SHA-256 校验。设置 `CUTFLOW_UPLOAD_DIR` 后可使用 `/api/local/uploads` 下的开发接口，分片使用 `Upload-Offset` 和 `application/octet-stream`。完成请求会执行格式探测，失败时会话保持未完成，可丢弃后重试。该接口使用内部协议，尚未实现 tus。未完成的会话 24 小时后失效，调用 `cleanup_expired()` 可清理，摘要错误时可调用 `discard()` 后重新创建。清理函数尚未由定时服务调用，已完成素材不在其清理范围内。接口没有账号隔离或项目关联，不能用于正式部署。

`apps/api/local_jobs.py` 是单机 SQLite 任务租约原型。`workers/media/local_worker.py` 可领取分析任务、续租并提交结果或失败阶段，超时和租约失效会按 10 秒、60 秒退避，最多尝试三次。`workers/media/local_reaper.py` 可独立轮询回收过期租约。尚未实现计划中的 PostgreSQL 和项目权限。取消或租约失效会阻止结果提交，并在处理阶段之间及转写片段之间停止后续工作，正在执行的 FFmpeg 或模型调用不会立即中断。不应用作生产队列。

开发接口可通过 `CUTFLOW_JOBS_DB` 和 `CUTFLOW_MODEL_DIR` 配置任务数据库与本地模型目录，再通过 H5 或 `/api/local/analyses` 提交已完成的上传，并查看任务状态。执行器需使用同一个数据库路径运行，默认单次处理一个任务，添加 `--watch` 可持续轮询。退出信号会等待当前分析结束。页面刷新后可凭任务编号查询，已完成结果需要主动载入。上述接口尚无身份校验和项目归属。取消只阻止结果提交，不会终止运行中的进程。真实模型推理及 H5 任务流程尚未完成端到端验证。

服务端集成测试覆盖合成视频的分片上传、格式检测、分析任务创建、执行器处理和候选返回，其中转写环节使用模拟结果，不代表真实语音识别效果。

## H5 选段页面

启动本地 API 后，在另一个终端运行：

```powershell
cd apps/h5
npm install
npm run dev
```

打开终端显示的本地地址，可填写主题、必含词和逐句时间码，并调用本地接口查看候选及前后语境。可选择本地视频，点击时间定位原声。配置上传目录后可上传和续传素材，创建项目时可绑定已完成的上传。选择候选或手选原文后可调整首尾句、字幕和构图并执行本地校验。配置本地数据库后可创建项目、保存版本并凭编号恢复最新版本。新项目会保存主题和目标时长，旧项目可能需要补填主题。当前仅支持字幕和转写句子一一对应的项目，需自行确保转写对应所选视频。视频预览导出和项目管理尚未接入。

从 [规划导航](docs/README.md) 开始。想先看效果可直接读 [手机审片线框](docs/03-h5.md)，评估开发量可看 [交付与验收](docs/07-delivery.md)。

```text
cutflow-agent/
├─ docs/                   调研、产品、交互、工程、验收
│  └─ audits/              三轮文档审计
├─ apps/
│  ├─ h5/src/
│  │  ├─ pages/            页面和路由
│  │  ├─ components/       播放器、句子列表、任务提示
│  │  └─ services/         上传、会话与状态同步
│  └─ api/                 项目、权限、任务、媒体访问
├─ packages/
│  ├─ contracts/           接口与剪辑清单的版本化定义
│  └─ planner/             目标解析、候选排序、规则校验
├─ workers/media/          探测、转写、预览、导出、质检
├─ infra/                  单机环境、运行配置与清理任务
└─ tests/
   ├─ fixtures/            合成样例和预期时间点
   ├─ evaluation/          选段质量、成本与耗时评测
   └─ e2e/                 H5 端到端场景
```

第一项开发验证是用一段带已知切点的授权素材，跑通“保留指定原话 → 生成低清样片 → 对照原声 → 导出同版成片”。先确认这条路径可信，再扩大素材类型。
