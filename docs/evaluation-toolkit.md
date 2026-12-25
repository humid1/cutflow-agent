# 第三批离线评测与证据核验工具说明

本文说明 `tests/evaluation/` 下为 [交付验收计划](07-delivery.md) 第 2–4 节准备的离线评测、证据核验与原型脚手架工具。所有工具都在本机运行、不改动生产任务队列和 `workers/media/render.py` 的单连续区间模型（`render_version=portrait-v3`），并配有单元/集成测试（`tests/test_blind_eval.py`、`test_candidate_eval.py`、`test_anchor_bench.py`、`test_device_acceptance.py`、`test_pause_trim.py`，以及补充工具的 `test_boundary_eval.py`、`test_anchor_subtitles_t11.py`、`test_latency_bench.py`、`test_human_metrics.py`）。

**边界声明（务必先读）**：

- 这些工具解决的是“真实验收来了以后怎么打包盲评、怎么核验证据完整性、怎么算指标、怎么做离线对照”的问题。**工具本身测试通过不等于第三批验收通过。**
- 截至本文日期，以下事项**仍未完成**：T01–T13 真机验收（iOS Safari、Android Chrome、桌面 Chrome 交叉操作）、20 条授权自然口播双人独立盲评与第三人裁决、授权固定 10 分钟 1080p 素材的 20 次正式处理耗时验收（本机已跑公开语料拼接的合成负载 20 次实测，见 §6.3）、人工句界真值上的句界验收、5 人真实试剪人工节省与 20 条 8 阶段人工计时、真实语义向量模型在授权语料上的召回对照、真实口播去停顿听感评测、iPhone/安卓真机拍摄的 HEVC/HDR 原始样本测试（现有 HEVC 验证使用本机 `libx265` 合成样本）。
- 所有脚本都拒绝用占位字段、`syntheticDataUsed=true`、合成表或缺文件的记录冒充验收通过；但它们只能核验**形式完整性与一致性**，不能证明人真的看了片子或操作了手机，最终判定仍由 QA 负责人和审片人负责。

## 0. 共用样片清单（manifest）格式

`blind_eval.py` 和 `candidate_eval.py` 共用同一种样片清单（UTF-8 JSON）：

```json
{
  "samples": [
    {
      "id": "sample-01",
      "topic": "阴天窗边人像布光",
      "targetSec": 45,
      "requiredKeyword": "阴天",
      "durationMs": 600000,
      "mediaPath": "clips/sample-01.mp4",
      "sentences": [
        {"id": "s1", "startMs": 0, "endMs": 4800, "text": "今天我们分享阴天窗边布光。"}
      ],
      "reference": [{"inMs": 12000, "outMs": 56000}],
      "arms": {
        "rules": [{"firstSentenceId": "s3", "lastSentenceId": "s12", "inMs": 12000, "outMs": 57000}],
        "candidate-b": [{"firstSentenceId": "s4", "lastSentenceId": "s13", "inMs": 15000, "outMs": 60000}]
      }
    }
  ]
}
```

约束：

- `id` 唯一（≤100 字符）；`topic` 非空；`targetSec` 只能是 `30` / `45` / `60`；`requiredKeyword` 可空。
- `sentences` 可内联，也可用 `sentencesPath` 指向清单所在目录内的 JSON（支持直接数组、`{"sentences": [...]}` 或分析产物 `{"transcript": {"sentences": [...]}}` 结构；路径不允许越出清单目录）。句子按 `id` 唯一、`endMs > startMs`、时间递增且不重叠校验。
- `reference` 为单个 `{"inMs":...,"outMs":...}` 或非空区间数组，表示人工认可的连续参考区间（不得超过 `durationMs`）。
- `blind_eval.py` 要求 `arms` 为 1–6 个方法臂，每个方法臂 1–20 条候选，且**所有样片的方法臂集合完全一致**；`candidate_eval.py` 允许只用本地生成的方法臂而不写预计算 `arms`。
- `mediaPath` 是相对于清单目录的相对路径（不含 `..`），用于审片人回听原声定位。

## 1. 双人盲评打包与计分：`blind_eval.py`

实现 `docs/07-delivery.md` 第 3 节的盲评口径：

- 审片人拿到的表**不含方法臂名称**（只给随机 12 位 hex `blindId`），每个审片人看到的事项顺序**独立随机打乱**。
- 每个候选按 5 个布尔维度独立判定：`onTopic`（切题）、`complete`（完整）、`faithful`（保真）、`usable`（可用）、`reversal`（是否严重反转原意）。
- 候选合格（`usable`）的判定采用 `onTopic && complete && faithful && usable` 四项全为真；`reversal=true` 单独累加严重反转计数。
- 样片在某方法臂下“至少有 1 条候选合格”即计该样片在该方法臂下可用；选段可用率 = 可用样片数 ÷ 样片总数。
- 两人对同一候选的 5 元组评分只要有任何一项不同，就必须在裁决文件中给出该候选的最终评分；未裁决或缺评分一律记为 `unresolved`，此时 `complete=false`，任何方法臂都不会 `meetsTargets=true`。
- `meetsTargets=true` 需要同时满足：非 `--dry-run`、样本数 ≥20、无未裁决/缺失评分、选段可用率 ≥0.80、严重反转原意数 ==0。未全部达标且未加 `--dry-run` 时 CLI 退出码为 1。

命令示例（建议加 `PYTHONUTF8=1`，Windows PowerShell 用 `$env:PYTHONUTF8 = '1'`）：

```powershell
# 1) 校验正式 20 条清单（--min-samples 默认 20）
.venv/Scripts/python tests/evaluation/blind_eval.py check --manifest frozen_manifest.json

# 2) 打包审片表与解盲钥匙（--seed 仅用于测试/复现，正式盲评可省略）
.venv/Scripts/python tests/evaluation/blind_eval.py pack `
  --manifest frozen_manifest.json --out-dir blind_run --raters "reviewerA,reviewerB"

# 3) 两位审片人提交评分后计分（有分歧时附 --adjudication）
.venv/Scripts/python tests/evaluation/blind_eval.py score `
  --manifest frozen_manifest.json --key blind_run/unblind_key.json `
  --scores blind_run/rater_reviewerA.json blind_run/rater_reviewerB.json `
  --adjudication adjudications.json
```

评分表填写方式：审片人在 `rater_<id>.json` 的顶层 `scores` 对象里按 `blindId` 填入 `{"candidates": [{"onTopic": true, "complete": true, "faithful": true, "usable": true, "reversal": false}, ...]}`，`candidates` 顺序与该 `blindId` 在 `items` 中出现的 `candidates` 顺序一致。支持直接回填评分文件（保留 `raterId`、`scores`）后传给 `score`。

裁决文件 `adjudications.json` 格式（键为 `<blindId>:<candidateIndex>`，`candidateIndex` 从 0 开始）：

```json
{
  "adjudications": {
    "0123456789ab:0": {"onTopic": true, "complete": true, "faithful": false, "usable": false, "reversal": false}
  }
}
```

`unblind_key.json` 记录 `blindId -> {sampleId, arm}` 映射，**在两人评分与第三人裁决全部提交前不得发给审片人**。

## 2. 选段与重排离线对照：`candidate_eval.py`

用途：在拿到真实语料后，对预计算候选或本地生成的候选做**机械代理指标**对照（与人工盲评分清楚）。

- 机械代理合格条件：与任一人工参考区间 `IoU >= --iou-threshold`（默认 0.5）**且** `requiredKeyword`（若提供）字面命中 **且** 候选时长在 20–75 s 内。输出 `sampleHit`（该样片是否至少有一条代理合格候选）、`keywordSatisfiedRate`、`summary` 汇总和两两配对的 `pairwiseMcNemarTable`（`bothHit` / `leftOnlyHit` / `rightOnlyHit` / `neitherHit`，供后续做 McNemar 检验）。注意 vector 臂目前是对 `planner.select` 规则筛出的主题候选窗口**重排**，词法过滤仍在，因此不是纯向量召回。
- 输出永远带 `officialBlindReview: false` 与 `metricScope` 说明，不能替代第 1 节的人工盲评。

命令示例：

```powershell
# A. 本地生成 rules 基线 + hashing 向量重排基线（完全离线、无需模型文件）
.venv/Scripts/python tests/evaluation/candidate_eval.py --manifest frozen_manifest.json `
  --rules-arm --vector-arm --vector-backend hashing

# B. 本地 sentence-transformers 语义模型（必须给本机已存在的模型目录，绝不联网下载）
.venv/Scripts/python tests/evaluation/candidate_eval.py --manifest frozen_manifest.json `
  --rules-arm --vector-arm --vector-backend sentence-transformers --vector-model D:\models\bge-small-zh

# C. 本地回环 Ollama 重排臂（未设置有效 CUTFLOW_RERANK_MODEL 时直接报错退出，不伪造结果）
.venv/Scripts/python tests/evaluation/candidate_eval.py --manifest frozen_manifest.json --rules-arm --ollama-arm
```

说明：

- `hashing` 后端是确定性的字符/词哈希向量基线（`HashingVectorizer.nonSemantic = True`），**不是训练得到的语义模型**，只用来验证重排管线和作为弱对照。
- `sentence-transformers` 后端用 `SentenceTransformer(path, local_files_only=True)` 加载本地目录；目录不存在抛 `FileNotFoundError`，缺少依赖抛 `RuntimeError`。生产 Python 依赖未强制引入 `sentence-transformers`。
- 如果样片自带预计算 `arms`，也可以只评预计算臂；但预计算臂名不能与同时指定的本地臂名（`rules`、`vector-hashing` 等）重名，各样片最终参与比较的臂集合必须一致。

## 3. 真机验收证据包核验：`device_acceptance.py`

该命令在标准输出或错误输出被重定向时使用 UTF-8；交互式终端保留终端自身编码。将 JSON 交给其他程序时应按 UTF-8 解码，并检查退出码及报告内容。

按 `docs/07-delivery.md` 第 2 节管理 T01–T13 证据目录：

- `init` 生成 `acceptance_manifest.json` 与 `evidence/` 目录。默认平台要求：`T01`、`T02`、`T05`、`T07`、`T08`、`T11`、`T12` 必须有 `ios-safari` 与 `android-chrome` 记录；`T13`（桌面上传、手机登录审片）额外要求 `desktop-chrome`；其余用例默认要求 `desktop-chrome` 记录，也可自行补充移动端记录。微信内置浏览器 `wechat-webview` 作为允许的观察项，不替代上述必需平台。
- 每条 `records[]` 必填：`platform`、`deviceModel`、`osVersion`、`browserVersion`、`isPhysicalDevice`、`network`、`build`、`configSummary`、`expected`、`observed`、`evidenceFiles`、`conclusion`、`tester`、`retestReviewer`、`date`（`YYYY-MM-DD` 且真实日期）、`syntheticDataUsed`（验收证据必须为 `false`），以及用于 `add-record` 的 `caseVerdict`（`PASS`/`FAIL`/`BLOCKED`/`NOT_RUN`）。
- 硬性拒绝规则：空字符串或占位词（`TBD`/`TODO`/`N/A`/`PENDING`/`待补`/`待定`）、移动端记录 `isPhysicalDevice != true`、`syntheticDataUsed != false`、证据文件不在包内/不存在/为空/`sha256` 不匹配、必需平台缺失、用例 `verdict != PASS`。
- `verify` 只有在 13 个用例全部满足上述条件且无缺失/多余用例时返回 `all13CasesAccepted=true` 并以退出码 0 结束，否则退出码 1。输出附 `scopeNotice`：脚本只核验记录完整性与证据哈希，单条业务结论是否满足预期仍由人工 QA 判定。

命令示例：

```powershell
# 1) 初始化证据包目录
.venv/Scripts/python tests/evaluation/device_acceptance.py init `
  --bundle-dir acceptance/2026-12-24 --build 8bb956b --sample-code authorized-clip-01

# 2) 每完成一台设备的一条用例，先把证据（录屏、截图、日志）放进 bundle/evidence/，
#    填写 record.json（含 evidenceFiles 的相对路径与 sha256）后追加/替换对应平台记录：
.venv/Scripts/python tests/evaluation/device_acceptance.py add-record `
  --bundle-dir acceptance/2026-12-24 --case-id T01 --record path/to/T01-ios-safari.json

# 3) 整包核验
.venv/Scripts/python tests/evaluation/device_acceptance.py verify --bundle-dir acceptance/2026-12-24
```

计算证据文件 SHA-256（PowerShell）：`(Get-FileHash -Algorithm SHA256 evidence/T01-ios-safari.mp4).Hash.ToLower()`。注意 `add-record` 要求 `record.evidenceFiles` 中的文件**已经复制进 `bundle-dir` 内**，`path` 使用相对 `bundle-dir` 的路径（例如 `evidence/T01-ios-safari.mp4`）。

## 4. 机械锚点与处理耗时工具：`anchor_bench.py`

### 4.1 锚点误差与双版一致性

按 `docs/07-delivery.md` 第 3 节口径：

- 闪帧检测：全帧 `signalstats` 的 `YMAX` 序列，取中位数为黑场基线，以 `baseline + 0.5*(peak-baseline)` 为自适应阈值，连续亮帧合并为一次闪烁并取首帧时间（`帧号 / 30`）。全帧 `YMAX` 不依赖白块在画面中的位置或补边偏移（已用 640×360 源片与 540×960 补边 `portrait` 渲染实测，误差 0 ms）。
- 音频脉冲检测：`ffmpeg silencedetect=noise=-35dB:d=0.04` 非静音段起点。
- 一对一匹配：期望锚点与实测时间做全局最近距离一对一配对（避免一个实测点重复命中多个期望锚点）。
- 达标条件（`mechanicalPass`）：`preview` 与 `export` 各自的时长误差绝对值 ≤100 ms、闪帧与音频脉冲锚点全部匹配且误差绝对值 ≤100 ms，并且两版对应事件最大时间差 ≤1 帧（30 fps 即 33.333 ms，`crossVersionPasses`）。

命令示例：

```powershell
# 生成带已知闪帧（白色块 100 ms）+ 1 kHz 音频脉冲（120 ms）的合成基准片
.venv/Scripts/python tests/evaluation/anchor_bench.py synth-source `
  --out anchor_src.mp4 --duration 70 --anchors-ms 5000 15000 25000 45000 60000

# 用生产流程对 inMs=2000, outMs=47000 区间生成 preview.mp4 与 export.mp4 后评分：
.venv/Scripts/python tests/evaluation/anchor_bench.py anchors `
  --preview preview.mp4 --export export.mp4 --in-ms 2000 --out-ms 47000 `
  --anchors-ms 5000 15000 25000 45000 60000
```

合成片只验证测量链路和机械时间映射；正式机械正确性报告还应包含人工字幕锚点核对（对照外置 SRT/烧录字幕时间点）以及真实渲染管线的运行记录。

### 4.2 处理耗时统计（Python 库函数）

`measure_latencies(run_fn, runs=20)` 与 `check_latency_targets(analysis_ms=..., export_ms=...)` 供调用方在自己的 Python 基准脚本中包装真实分析/导出流程（例如循环调用本地 API 或子进程命令，禁用产物复用、模型预热、单任务串行）：

- `measure_latencies` 返回 `medianSeconds`、`p95Seconds`（升序最近秩第 `ceil(0.95*n)` 个，n=20 时即第 19 个值）、`failureCount`、`complete20Runs`（要求请求 ≥20 且成功 ≥20）及逐次失败原因。
- `check_latency_targets` 对照文档门槛：分析中位数 ≤300 s、45 s 高清导出中位数 ≤90 s，且必须满 20 次成功、无失败才算 `meetsTarget=true`。
- 该部分以库函数形式提供并有打桩单测（精确验证 median/P95/失败计数）；直接驱动真实模型与生产队列的执行脚本见 §6.3。

## 5. 半自动去停顿离线原型：`pause_trim.py`

为什么放在 `tests/evaluation/` 而不进生产：当前生产版本文档是**单连续区间**（`inMs..outMs`），字幕时间映射、`portrait-v3` 渲染与导出质检都建立在这一假设上。多段跳切会改变时长、字幕映射与预览确认语义，`docs/02-product.md` 将其列为另行验证方向。因此先用离线原型收集真实口播的听感与误切证据。

流程：**能量建议 → 人工确认 → 保留段拼接渲染 + EDL 输出**。

1. `propose`：抽取 16 kHz 单声道 PCM，按 10 ms 窗计算 RMS dBFS，连续低于 `--silence-db`（默认 -42 dB）且净时长 ≥ `--min-pause-ms`（默认 600 ms）的区段作为候选，首尾各保留 `edge_buffer_ms`（默认 120 ms）保护；若传入 `--protected`（转写句/词区间 JSON 数组），与保护区重叠（含 ±40 ms 余量）的停顿不建议删除。输出状态固定为 `PROPOSAL_ONLY_NEEDS_HUMAN_CONFIRMATION`。
2. 人工选择：确认哪些 `pause id` 需要删除（或给出自定义区间）。未知 `id`、越界区间、全部删光都会被拒绝。
3. `render`：用 FFmpeg `trim`/`atrim` + `concat` 以**原速**拼接保留段（libx264 CRF 20 + AAC 160k），用 `ffprobe` 实测输出时长并与 EDL 期望时长比对，输出 `durationErrorMs` 与逐段 `edl`（`sourceInMs`/`sourceOutMs` → `outputInMs`/`outputOutMs`）。结果状态固定为 `OFFLINE_PROTOTYPE_REQUIRES_LISTENING_REVIEW`。

命令示例：

```powershell
# 1) 提出建议（可选 --protected sentences.json）
.venv/Scripts/python tests/evaluation/pause_trim.py propose `
  --source authorized_clip.mp4 --out proposal.json --min-pause-ms 600 --silence-db -42

# 2) 人工确认删除部分 pause id（写 removals.json: {"removeIds": ["pause0", "pause2"]}，也可直接写 [{"inMs":...,"outMs":...}] 列表）
#    render 只接受区间渲染，按 id 删除需同时传 --proposal；直接传区间列表可不传 --proposal。
.venv/Scripts/python tests/evaluation/pause_trim.py render `
  --source authorized_clip.mp4 --proposal proposal.json --removals removals.json `
  --out-video trimmed.mp4 --edl-out trimmed_edl.json
```

合成纯音+静音测试已验证建议检出、保护区过滤、按 id 部分删除及真实 FFmpeg 拼接后的时长误差 ≤120 ms（在测试断言中 ≤120 ms 通过，目标口径参考 100 ms）。**真实口播的呼吸感、断句自然度、误切辅音/尾音等听感问题必须由人回听评估**，本原型未接入 H5 或生产渲染队列，也不重排字幕时间轴。

## 6. 补充验收工具（2026-12-24 第二批离线工具之后追加）

以下 4 组工具进一步覆盖 `07-delivery.md` 第 3 节此前只有文字口径、没有可执行核验工具的项目。它们同样配有自动化测试（`tests/test_boundary_eval.py`、`test_anchor_subtitles_t11.py`、`test_latency_bench.py`、`test_human_metrics.py`），**测试通过同样不等于正式验收通过**。

### 6.1 句界绝对误差中位数与 P95：`boundary_eval.py`

对应 `07-delivery.md` 第 48 行“对照转写器时按统一标点和空白规则计算字错率……另报句界绝对误差中位数与 P95”（CER 已有 `cer.py` / `cer_batch.py`，此前缺句界误差工具）。同时报告两组口径，避免把“分段数量不同”硬凑成配对：

- **`matchedBoundaries`**：按文本相似度（LCS 相似度）与时间重叠做单调最大权匹配，只有成功配对的参考句与识别句才比较 `startMs` / `endMs` 绝对误差；未配对上的参考句/识别句单独计入 `unmatchedReferenceSentences` / `unmatchedHypothesisSentences`（拆句/并句问题因此不会被强行配对掩盖）。
- **`cutPoints`**：每个参考相邻句间的中点（切点真值）去匹配识别稿内部切点，衡量“在句界下刀”偏了多少毫秒；同时报告 `coverageRate` 与 `missingCutCount`（识别稿漏切/多合并导致找不到对应切点的比例，绝不把漏切当成 0 ms 误差或仅从分母里悄悄删掉）。
- P95 取升序最近秩第 `ceil(0.95 × N)` 个值（N=20 即第 19 个）。
- **真值来源门槛**：`truthSource='human'` 且 `humanVerified: true` 且显式 `--official` 且 0 失败样本时，`officialEligible` 才为 `true`。`from-audio` 子命令用 `silencedetect` 自动提取非静音段作为参考，固定输出 `truthSource='audio-silence-auto'`、`officialEligible=false`，**仅供诊断，不能当作人工句界真值**。

命令示例：

```powershell
# 诊断：用静音检测自动提取参考区间（输出明确标注 officialEligible=false）
.venv/Scripts/python tests/evaluation/boundary_eval.py from-audio `
  --audio sample.wav --hypothesis analysis.json --noise-db -40 --min-silence-s 0.35

# 单样本：与人工标注句界比较
.venv/Scripts/python tests/evaluation/boundary_eval.py compare `
  --reference human_sentences.json --hypothesis analysis.json --truth-source human --human-verified

# 批量：manifest 形如 {"truthSource":"human","humanVerified":true,"samples":[{"id":"s1","reference":"r1.json","hypothesis":"h1.json"}]}
.venv/Scripts/python tests/evaluation/boundary_eval.py batch --manifest boundary_manifest.json --official --out report.json
```

### 6.2 人工字幕锚点与 T11 旋转/VFR/音画偏移核对（`anchor_bench.py` 扩展）

对应 `07-delivery.md` 第 32 行（T11“带旋转标记、可变帧率和原始音画偏移的基准片，检查方向、首尾和每个字幕锚点”）与第 44 行（“用已知时间码的合成闪帧、音频脉冲和人工字幕锚点逐个核对”）。在原有 `synth-source` / `anchors` 之外新增：

- **外置 SRT 核对 `compare_srt_cues`**：解析 SRT（拒绝倒序/重叠/非法时间），与人工期望 `{"startMs","endMs"}` 逐条一对一匹配，报告起止误差与最大绝对误差（≤100 ms）。
- **烧录字幕像素核对 `compare_burned_captions` / `burned_caption_intervals_ms`**：把**带字幕渲染成片**与**同区间同参数但不带字幕的干净参考渲染**逐帧做 `blend=difference` + `signalstats YAVG` 差分，从而只检测字幕出现/消失引起的像素变化，不受画面自身运动或补边影响；相邻活跃间隔间隔小于 250 ms 自动合并，再与期望字幕区间一对一匹配（误差 ≤100 ms）。
  > 注意：烧录字幕像素核对要求提供“同区间无字幕参考片”（生产路径可对 `document` 去掉 `captions` 渲染一次得到），不能拿另一段不同画面的视频做参考。
- **T11 基准生成与核对**：
  - `make_t11_source` / `synth-t11`：生成带 `rotation` 显示矩阵元数据（90/180/270/0）、真实可变帧率（`select` 丢帧后保留原始 PTS 间隔并用 `-fps_mode vfr` 封装）和指定原始音画偏移（`av_offset_ms` 正负均可，1 kHz 脉冲延迟播放、闪帧按原时刻出现）的基准片，画面内嵌红/绿/蓝三色方位标记用于方向比对。
  - `evaluate_t11_timing` / `t11`：
    1. 核对源片旋转元数据角度与是否真 VFR；
    2. **方向直立核对**：比对成片与 FFmpeg 自动旋转后的源片同一时刻画面上红↔绿、红↔蓝、绿↔蓝向量夹角差（≤6°），对补边、平移、等比缩放及 `contain`/`cover` 裁剪均稳健；若渲染器漏做旋转或方向反了会被直接判失败；
    3. **原始音画偏移保留核对**：计算每个锚点实测脉冲时间减去实测闪帧时间，与 `expected_av_offset_ms` 比较（误差 ≤100 ms）——验证“原始音画偏移被保留”而不是把声音强行拉到闪帧对齐；
    4. 闪帧锚点误差 ≤100 ms、时长误差 ≤100 ms、双版对应事件差 ≤1 帧（30 fps）。

命令示例：

```powershell
# 字幕锚点（人工字幕期望 anchor 为成片相对时间）
.venv/Scripts/python tests/evaluation/anchor_bench.py subtitle-anchors `
  --expected expected_cues.json --srt subtitles.srt `
  --rendered export.mp4 --clean-reference export_clean.mp4

# 生成 90° 旋转 + VFR + 音频延迟 350 ms 的 T11 合成基准片
.venv/Scripts/python tests/evaluation/anchor_bench.py synth-t11 `
  --out t11_src.mp4 --duration 70 --anchors-ms 5000 15000 25000 45000 60000 `
  --av-offset-ms 350 --rotation 90

# 用生产 render.py 对 t11_src.mp4 的 [2000, 47000] 区间生成 preview/export 后评分：
.venv/Scripts/python tests/evaluation/anchor_bench.py t11 `
  --source t11_src.mp4 --preview preview.mp4 --export export.mp4 `
  --in-ms 2000 --out-ms 47000 --anchors-ms 5000 15000 25000 45000 60000 `
  --av-offset-ms 350 --expected-rotation 90 --require-vfr
```

### 6.3 处理耗时 20 次实测脚本：`latency_bench.py` 与基准片生成 `make_latency_fixture.py`

对应 `07-delivery.md` 第 45 行（“同一台机器，固定 10 分钟 1080p 片，单任务、模型已加载，禁用产物复用。独立跑 20 次，从提交分析到候选就绪，另计 45 秒高清导出”）。此前仓库只有 `anchor_bench.measure_latencies` 库函数和打桩单测；`latency_bench.py` 把**真实模型与生产执行链**跑起来：

- **`preloaded`（默认）模型模式**：只构造一次 `faster_whisper.WhisperModel(..., local_files_only=True)`，先做一次完整预热解码（预热与模型加载耗时单独列在 `environment` 中，**不计入 20 次样本**），后续 20 次复用同一个模型实例。除模型常驻外，`_run_preloaded_transcription` **严格复刻生产 `transcribe.py` 的解码语义**：同样把 `topic` 与 `requiredKeyword` 拼为 `hotwords`（`analyze.py` 行为）、同样检测 `pathological_repetition` 与异常并在热词解码失败/病态重复时回退一次无热词解码（`hotwordsFallback=True`）、`NoSpeechDetected` 与生产一致直接抛出（计入失败样本，不静默回退）。每次触发回退都会在 `analysis.runsDetail` 中记录并汇总到 `analysis.hotwordsFallbackCount`（回退意味着多跑了一遍完整推理，耗时会如实反映在样本总耗时里）。这满足验收前提“模型已加载”，并和生产 `transcribe.py` 每次新建 `WhisperModel` 的行为区分开（如需对比生产每次新建模型的耗时，可显式传 `--model-mode production-fresh`）。
- **精确 45 秒导出负载**：导出窗口强制固定为源时钟上长度恰为 `45_000 ms` 的连续区间（起点取首个候选 `inMs` 并夹在 `[0, durationMs-45000]` 内；源片不足 45 秒直接报错，绝不拿更短片段冒充 45 秒导出），字幕为该区间内相交句子的相对时钟投影（裁切后不足 10 ms 的碎片按 `render_spec` 规则剔除）。**注意**：planner 候选片段本身长度可偏离 45 秒（例如 35.7 s），`build_edit` 又要求 `inMs/outMs` 等于首末句边界，因此 45 秒负载基准直接按精确窗口构造 revision 文档交给生产 `local_worker.run_one` → `render_verified` 渲染与 `check_output` 质检。
- **禁用产物复用与单任务串行**：每次都向真实 `LocalJobs`（SQLite）写入全新任务记录（每次生成新的随机 `request_key`、不设 `dedupe_key`），立即 `claim` 执行，排队耗时 ≈0 但仍保留在“提交→候选就绪”总耗时内；导出通过 `local_worker.run_one` 调用生产 `render_verified`（`portrait-v3` 渲染 + `check_output` 校验）。
- **阶段分解与失败如实计数**：分析与导出每次成功都记录总耗时及分阶段毫秒数（`probe` / `extract_audio` / `transcribe` / `select` / `workerRun`）；失败样本进入 `failures` 并计入 `failureCount`，绝不剔除重跑凑满 20 个成功值。`complete20Runs` 要求请求 ≥20 且成功 ≥20。
- **正式门槛与素材标签**：
  - `preconditions` 分别列出 `runsAtLeast20`、`allSucceeded`、`modelPreloaded`、`reuseDisabled`、`singleTaskSerial`、`source10Min1080p`（`durationMs ≥ 595000` 且宽高 `1920×1080`）。
  - 只有全部前提满足**且调用方未声明 `syntheticInput=true`** 时，`formalBenchmarkEligible` 才为 `true`（合成负载的机器前提仍可全为 `true` 供参考，但 `formalBenchmarkEligible` 强制为 `false`）。
  - `targets` 对照 `analysis` 中位数 ≤300 s、`export45s` 中位数 ≤90 s；`--runs 20` 且目标未全部达成时 CLI 退出码为 1。
  - 即使 `formalBenchmarkEligible=true`，报告仍带 `scopeNotice` 和 `source.syntheticInput` / `source.humanSourceConfirmed`：合成负载基准片不能替代“授权固定验收片”的人工确认。

基准片生成 `make_latency_fixture.py`：把调用方给定的音频目录（例如本机已有的 CC0 Common Voice mp3 文件）归一化后以固定种子乱序拼接、句间加静音（避免无限循环一句触发 Whisper 复读幻觉），配 `testsrc2` 1920×1080 30 fps 运动画面编码为 H.264/AAC MP4，生成旁边附 `.fixture.json`（内含 `syntheticLoad: true`）。它只用于可复现的机器负载测试。

命令示例：

```powershell
# 1) 生成 10 分钟 1080p 合成负载基准片（只在本机 output/ 下，不入库）
.venv/Scripts/python tests/evaluation/make_latency_fixture.py `
  --audio-dir output/commonvoice --out output/bench-10min-1080p.mp4 --duration 600

# 2) 跑 20 次模型常驻、禁用复用的分析与 45 秒高清导出基准
.venv/Scripts/python tests/evaluation/latency_bench.py `
  --source output/bench-10min-1080p.mp4 --model output/whisper-tiny `
  --topic '公路' --target-sec 45 --runs 20 --device cpu --model-mode preloaded `
  --synthetic-input --out output/latency-bench-20runs.json
```

#### 本机 20 次实测记录（2026-12-24，合成机器负载，非正式验收达标结论）

- **机器与运行环境**：AMD Ryzen 7 5700X（8 核 16 线程，逻辑核 16），内存 31.89 GiB，Windows 11（10.0.26200），Python 3.12.7，faster-whisper 1.2.1，FFmpeg 9.0（gyan.dev full build）；模型为本地 `output/whisper-tiny`（`device=cpu`、`compute_type=int8`、`local_files_only=True`），非正式验收拟用的较大模型规格。
- **素材**：`output/bench-10min-1080p.mp4`（本机生成，未入 git；435,722,532 字节，`durationMs=600000`、1920×1080、30 fps），音频为 12 条公开 CC0 Common Voice 普通话短句按 `seed=42` 乱序循环排布、句间 1.0 s 静音，视频为 `testsrc2` 1080p 合成运动画面，旁边附 `.fixture.json`（`syntheticLoad: true`）。
- **执行前提与结果**：模型只加载一次（加载耗时 0.219 s、预热耗时 31.547 s，均单列不计入样本），每次全新 `LocalJobs` 任务与随机 `request_key`（无 `dedupe_key`、无产物复用），串行立即 `claim` 执行；导出通过 `local_worker.run_one` 跑生产 `render_verified`（`portrait-v3`）与 `check_output`。

| 指标 | 成功 / 请求 | 失败次数 | 中位数 | P95（升序第 19 个） | 门槛（中位数） | 达标 |
|---|---|---|---|---|---|---|
| 提交分析 → 候选就绪 | 20 / 20 | 0 | **45.11 s**（第 10、11 值 44.984 / 45.235 s 均值） | **47.813 s** | ≤300 s | 单指标达标 |
| 精确 45 秒高清导出（1080×1920） | 20 / 20 | 0 | **17.453 s**（第 10、11 值 17.407 / 17.500 s 均值） | **18.484 s** | ≤90 s | 单指标达标 |

- **样本极值与分阶段统计（n=20 成功样本）**：
  - 分析总耗时范围 28.609–53.062 s，每次均产出 3 个候选；分阶段均值分别为 `probe` 57.1 ms、`extract_audio` 333.5 ms、`transcribe` 43,826.1 ms、`select` 6.0 ms（其余为 `LocalJobs` 建库写入、`set_stage`/`finish` SQLite 事务开销，约几十毫秒）。
  - 45 秒导出源窗口精确为 `[555000, 600000)`（`targetDurationMs=45000`，含 2 条字幕投影），`workerRun`（生产渲染 + `check_output`）范围 16.672–19.078 s，均值 17,472.6 ms。
  - `preconditions` 六项机器前提（`runsAtLeast20`、`allSucceeded`、`modelPreloaded`、`reuseDisabled`、`singleTaskSerial`、`source10Min1080p`）全部为 `true`，`targets.targetsMet=true`，CLI 退出码 0；但因 `syntheticInput=true` 且 `humanSourceConfirmed=false`，`formalBenchmarkEligible=false`。

- **本次实测顺带暴露的两个重要事实（均已修正工具或如实记录，未掩盖中间失败）**：
  1. **热词解码越界与生产回退的净开销**：第一轮实现 `_run_preloaded_transcription` 时漏写了生产 `transcribe.py` 的无热词回退，结果同素材 20 次分析 **18 次失败**（报错 `Transcript timestamps must be ordered and within the source`，另 2 次成功耗时 29.219 s 与 26.172 s，原始报告留存在本机 `output/latency-bench-20runs-bench-no-fallback-bug.json`）。诊断确认根因不是超时，而是带 `hotwords='公路'` 解码时末句温度回退随机越界：独立连测 5 次全部尾句结束超出片尾 **3.46–19.88 s**，同一音频去掉热词后连测 5 次全部通过（末句稳定在 598.66 s）。修正为与生产 `transcribe()` 完全一致的回退语义后重跑，得到上表 20/20 成功；其中 **18/20 次触发了 `hotwordsFallback`**（`modelWarmupHotwordsFallback=false`），触发回退的 18 次整次分析均值 45.85 s，未触发的 2 次分别为 30.765 s 和 28.609 s。这说明在该合成负载与 tiny 模型上，热词提示不仅很少被直接采用，还把大部分分析变成了“两遍完整转写”。在授权自然口播上是否有净收益仍需专门对照（见 `remaining-improvements.md` §5）。
  2. **候选片段 ≠ 45 秒导出负载**：第一轮修好回退后，候选 1 实际长度为 35.7 s（`planner` 允许窗口时长偏差，`build_edit` 又把 `inMs/outMs` 绑定到首末句边界），直接导出候选得到中位数 16.414 s 属于**35.7 秒导出**而非验收规定的 **45 秒导出**，故未采用该数字作结论，改为精确锁定 `45_000 ms` 窗口后重跑出上表 17.453 s 的正式口径结果。对应中间报告保留在 `output/latency-bench-20runs-candidate-35.7s-export.json` 备查，未入 git。

- **边界声明（必读）**：以上结果只证明 `latency_bench.py` 在真实模型与生产渲染管线上可完成 20 次无复用串行测量，并提供**这台开发机 + tiny(int8, CPU) + 合成乱序短句素材**下的参考负载水平。它**不是**正式 10 分钟授权固定片、不是正式模型规格、未经过真机上传链路，`formalBenchmarkEligible=false`，不能据此宣称 `docs/07-delivery.md` 处理耗时验收已通过。

### 6.4 人工节省 (B-C)/B 与 8 阶段耗时分解：`human_metrics.py`

对应 `07-delivery.md` 第 46 行（“人工节省：每人先记录惯用工具主动耗时 B 与剪序主动耗时 C，计算 `(B-C)/B`……未完成单列失败，补足 5 对有效记录……中位数 ≥ 30%”）和第 48 行（“同步记录选片至首次可播放成片的总耗时，分别列出文件摘要、上传、排队、转写、挑片、人工审片、预览和导出。保留失败项及原因……不足 20 个成功值时补测并同时报告总尝试数”）。

- **`savings` 子命令（5 人配对人工节省）**：
  - 输入 JSON 数组（或 `{"pairs": [...]}`），每条含 `pairId`、`personId`、`baselineSeconds`（B）、`cutflowSeconds`（C）、`completed`（布尔，B 与 C 均完成才算完成）、`difficultyComparable`（布尔，记录人确认两次任务难度相近）、可选 `synthetic`。
  - 未完成或难度不相近的配对列入 `excludedOrFailedPairs`（带原因），不计入 5 对有效配对，也不把部分耗时常塞进节省率。
  - **负节省不丢弃**：剪序比惯用工具更慢（`C > B`，`(B-C)/B < 0`）是有效观测，必须保留参与中位数，禁止删负值美化数据。
  - `meetsTarget=true` 需要：`validPairs == 5` 且 `distinctValidPersons == 5`（同一个人贡献 5 次不算 5 人）、中位数 ≥0.30、无任何 `synthetic=true` 记录；未达标时加 `--official` 退出码为 1。若试剪中产生了多于 5 对有效记录，工具**不会**自动挑选节省率最高的 5 对，要求调用方按事先约定的抽样规则（例如每人固定第 1 对）提交恰好 5 对，以防事后挑选样本美化中位数。
- **`timeline` 子命令（8 阶段选片至成片耗时）**：
  - 8 个阶段固定为 `fileSummary`、`upload`、`queue`、`transcribe`、`pick`、`humanReview`、`preview`、`export`。
  - `totalSelectionToFirstPlayableMs` **只对已完成且 8 个阶段全部有实测值的样本求和与分布**，绝不把缺失的人工审片时间按 0 ms 填补。缺失某阶段的已完成记录数单独列在 `missingStageCounts` 与 `incompleteStageSamples`。
  - 无论成功失败，`attemptSummary` 同时报告 `totalAttemptsReported`、`completedAttempts`、`failedAttempts`，失败原因列在 `failures`。`official20Complete` 要求 `--official`、完整 8 阶段样本 ≥20、无失败记录且无合成标记。
  - `--jobs-db` 可直接从 `LocalJobs` SQLite 提取**机器侧**的排队、转写（`probe`/`extract_audio`/`transcribe`/`select` 阶段事件求和）、预览、导出耗时；`fileSummary` / `upload` / `pick` / `humanReview` 属于人或客户端侧计时，一律置为 `null` 并输出 `extractionNotice` 提醒补录人工计时，绝不从任务库编造。

命令示例：

```powershell
.venv/Scripts/python tests/evaluation/human_metrics.py savings --pairs human_pairs.json --official
.venv/Scripts/python tests/evaluation/human_metrics.py timeline --records stage_records.json --official
.venv/Scripts/python tests/evaluation/human_metrics.py timeline --jobs-db path/to/jobs.sqlite
```

## 7. 与已有评测工具的关系

`tests/evaluation/` 下原有工具继续用于对应环节，可与本文工具串成完整证据链：

- `cer.py` / `cer_batch.py`：字错率计算（见 [评测工具说明](asr-evaluation.md)），用于授权语料转写质量与热词净收益统计。
- `word_timing.py` / `word_timing_reference.py`：词级时间戳覆盖与句界误差离线对照（见 [词级时间戳调研](word-timing-investigation.md)），可为 `pause_trim.py` 提供保护区或句界真值核对。
- `workers/media/project_cost_report.py`：按项目归集任务次数、净执行秒数与存储字节，可与 `anchor_bench.measure_latencies` 的单片耗时统计互补（外部模型计费与下载流量仍未归集）。

## 8. 仍需外部条件才能完成的真实验收清单

1. **真机矩阵**：至少一台 iPhone（Safari）和一台 Android（Chrome），外加桌面 Chrome，跑完 T01–T13 并用 `device_acceptance.py verify` 留存证据包；另需真机拍摄的 HEVC/HDR 原片测试上传拒绝与转码指引（当前只有合成 `libx265` 样本）。T11 在本机可用 `synth-t11` / `t11` 先核对机械处理链，但仍需真机对基准片上传、选段、审片与成片方向/首尾/锚点核对。
2. **20 条授权自然口播双人盲评**：预先冻结 20 条授权样片与人工参考区间（与开发调参集隔离），用 `blind_eval.py pack` 分发，双人独立评分 + 第三人裁决后用 `score`（不带 `--dry-run`）验收 ≥80% 可用率与 0 严重反转。
3. **人工节省 (B-C)/B 与 8 阶段总耗时**：找 5 名不同受试者做配对试剪，记录惯用工具主动耗时 B 与剪序主动耗时 C，用 `human_metrics.py savings --official` 核验中位数 ≥30%；选片至首次可播放成片的 8 个阶段（尤其挑片与人工审片）需人工计时填入记录后用 `human_metrics.py timeline --official` 核验，机器报表只能提供部分阶段。
4. **授权固定片的处理耗时 20 次实测**：在目标验收机器上用**正式授权的 10 分钟 1080p 固定片**和**生产拟用模型规格**跑 `latency_bench.py --runs 20`（确认 `formalBenchmarkEligible=true` 并由 QA 确认 `humanSourceConfirmed`）；开发机上用公开语料拼接的合成负载片跑出的数字只作机器性能参考。
5. **人工句界真值核对**：`boundary_eval.py` 已能算句界中位数与 P95，但正式验收需人工标注句界（`truthSource=human`、`humanVerified=true`），不能用 `from-audio` 的自动静音边界冒充。
6. **语义重排/召回对照**：在本机准备好合法授权的 `sentence-transformers` 模型目录（或本地 Ollama 重排模型），用 `candidate_eval.py` 跑离线代理对照，再把差异候选交给 `blind_eval.py` 做盲评决定默认策略。
7. **去停顿听感验收**：对授权口播跑 `pause_trim.py propose` → 人工确认 → `render`，组织审片人回听 `trimmed.mp4` 判断误切与自然度；通过后才讨论是否以及如何扩展生产数据模型支持多区间编辑。
