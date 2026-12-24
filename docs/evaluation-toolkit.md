# 第三批离线评测与证据核验工具说明

本文说明 `tests/evaluation/` 下为 [交付验收计划](07-delivery.md) 第 2–4 节准备的离线评测、证据核验与原型脚手架工具。所有工具都在本机运行、不改动生产任务队列和 `workers/media/render.py` 的单连续区间模型（`render_version=portrait-v3`），并配有单元/集成测试（`tests/test_blind_eval.py`、`test_candidate_eval.py`、`test_anchor_bench.py`、`test_device_acceptance.py`、`test_pause_trim.py`）。

**边界声明（务必先读）**：

- 这些工具解决的是“真实验收来了以后怎么打包盲评、怎么核验证据完整性、怎么算指标、怎么做离线对照”的问题。**工具本身测试通过不等于第三批验收通过。**
- 截至本文日期，以下事项**仍未完成**：T01–T13 真机验收（iOS Safari、Android Chrome、桌面 Chrome 交叉操作）、20 条授权自然口播双人独立盲评与第三人裁决、10 分钟 1080p 真实素材 20 次处理耗时实测、真实语义向量模型在授权语料上的召回对照、真实口播去停顿听感评测、iPhone/安卓真机拍摄的 HEVC/HDR 原始样本测试（现有 HEVC 验证使用本机 `libx265` 合成样本）。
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
- 目前该部分以库函数形式提供并有打桩单测（精确验证 median/P95/失败计数），**尚未在固定 10 分钟 1080p 真实素材上完成 20 次实测**。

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

## 6. 与已有评测工具的关系

`tests/evaluation/` 下原有工具继续用于对应环节，可与本文工具串成完整证据链：

- `cer.py` / `cer_batch.py`：字错率计算（见 [评测工具说明](asr-evaluation.md)），用于授权语料转写质量与热词净收益统计。
- `word_timing.py` / `word_timing_reference.py`：词级时间戳覆盖与句界误差离线对照（见 [词级时间戳调研](word-timing-investigation.md)），可为 `pause_trim.py` 提供保护区或句界真值核对。
- `workers/media/project_cost_report.py`：按项目归集任务次数、净执行秒数与存储字节，可与 `anchor_bench.measure_latencies` 的单片耗时统计互补（外部模型计费与下载流量仍未归集）。

## 7. 仍需外部条件才能完成的真实验收清单

1. **真机矩阵**：至少一台 iPhone（Safari）和一台 Android（Chrome），外加桌面 Chrome，跑完 T01–T13 并用 `device_acceptance.py verify` 留存证据包；另需真机拍摄的 HEVC/HDR 原片测试上传拒绝与转码指引（当前只有合成 `libx265` 样本）。
2. **20 条授权自然口播双人盲评**：预先冻结 20 条授权样片与人工参考区间（与开发调参集隔离），用 `blind_eval.py pack` 分发，双人独立评分 + 第三人裁决后用 `score`（不带 `--dry-run`）验收 ≥80% 可用率与 0 严重反转。人工节省指标（5 人配对 `(B-C)/B` 中位数 ≥30%）仍需人工记录惯用工具耗时与剪序耗时。
3. **处理耗时 20 次实测**：固定 10 分钟 1080p 素材、模型预热、禁用复用、同机串行跑 20 次分析与 45 秒高清导出，用 `anchor_bench.measure_latencies` / `check_latency_targets` 统计中位数与 P95，记录机器型号、GPU/CPU、模型与构建号。
4. **语义重排/召回对照**：在本机准备好合法授权的 `sentence-transformers` 模型目录（或本地 Ollama 重排模型），用 `candidate_eval.py` 跑离线代理对照，再把差异候选交给 `blind_eval.py` 做盲评决定默认策略。
5. **去停顿听感验收**：对授权口播跑 `pause_trim.py propose` → 人工确认 → `render`，组织审片人回听 `trimmed.mp4` 判断误切与自然度；通过后才讨论是否以及如何扩展生产数据模型支持多区间编辑。
