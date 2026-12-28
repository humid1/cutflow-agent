# 06 · 接口与数据约定

[返回导航](README.md) · [任务状态](05-architecture.md) · [清单样例](04-agent.md)

以下是拟议契约，路径相对 `/api/v1`。时间点使用 UTC 时间字符串，媒体时长用整数毫秒，大小用字节。H5 按用户本地时间显示到期日。标识符由服务端生成。

当前本机原型另使用 `/api/local/uploads`：创建请求可选 `joinExisting: true`，在同一实例中加入同账号、相同摘要和大小且可继续的未完成上传；省略时保持独立创建。不同请求键允许指向同一进行中会话，原请求键重放仍指向原会话。状态响应包含该账号可访问的预期 `sha256`、大小、状态和偏移；该摘要不是对未完成前缀的独立校验。共用会话被主动放弃时，所有引用该会话的标签均须重新开始。详细约束见 [并发上传计划](concurrent-upload-plan.md)。

## 1. 资源与约束

| 资源 | 核心字段和约束 |
| --- | --- |
| Project | `id, ownerId, lifecycle, currentIntentId, currentRevision, expiresAt`。版本号在项目内单调递增，首次保存前为 0，改目标不归零 |
| Asset / Upload | `projectId, assetId, uploadId, sizeBytes, sha256, durationMs, uploadExpiresAt`。每项目最多一个已冻结原片 |
| Transcript | `id, assetId, modelVersion, sentences[], cues[]`。句子和字幕分别带不可变 ID、起止毫秒和原文 |
| Intent / Candidate | `intentId, assetId, transcriptId, topic, targetSec, requiredKeyword` 和 `candidateId, firstSentenceId, lastSentenceId, evidenceSentenceIds, reason, warnings`。每次改目标生成新意图，转写完成后绑定唯一转写快照 |
| Revision | `projectId + revision` 唯一。保存清单、父版本、渲染配置摘要和原始证据引用 |
| Job | `id, projectId, kind, state, stage, intentId, revision, attempt, leaseToken, retryOf, errorCode`。内部令牌不返回浏览器 |
| Artifact | `id, projectId, jobId, revision, kind, digest, storageKey`。回看视频绑定素材，样片和成片绑定版本。内部存储键不返回浏览器 |

## 2. 页面调用顺序

| 页面 | 方法及路径 | 主要约定 |
| --- | --- | --- |
| H1 | `POST /session`、`DELETE /session` | 邀请账号登录或退出，服务端会话与写请求防伪令牌 |
| H1 | `GET /projects` | 仅列本人项目，按更新时间倒序，返回阶段和到期时间 |
| H1–H6 | `GET /projects/{p}` | 恢复页面所需的活动上传信息、当前意图、最新版本、各类最近任务、历史导出引用、到期时间及可用操作 |
| H2 | `POST /projects` | 传名称、授权确认，返回 201 和项目 ID |
| H2 | `POST /projects/{p}/uploads` | tus 创建上传资源，传 `Upload-Length` 和含 SHA-256 的 `Upload-Metadata`，返回 201 与 `Location` |
| H2 | `HEAD /uploads/{u}`、`PATCH /uploads/{u}` | tus 1.0，按 `Upload-Offset` 续传。偏移不符返回 409，重查服务端偏移 |
| H2 | `POST /projects/{p}/assets` | 传 uploadId、文件摘要，核验全部字节后冻结，返回 assetId |
| H2、H4 | `POST /projects/{p}/analyses` | 传已确认的目标及预期的上一意图 ID，原子更新当前意图。返回 202、intentId 和 jobId。同素材可复用回看视频和转写 |
| H3、H5、H6 | `GET /jobs/{j}` | 返回阶段、状态、可重试性及错误，完成后附结果引用 |
| H3、H5、H6 | `POST /jobs/{j}/cancel`、`POST /jobs/{j}/retry` | 取消未完成任务，失败或已取消且仍适用时可手动重试 |
| H4、H5 | `GET /projects/{p}/analyses/{i}` | 按意图取候选、原文、字幕和回看媒体引用。零候选为合法结果 |
| H4、H5 | `POST /projects/{p}/revisions` | 传基础版本、首尾句 ID、构图和字幕修订。保存时校验清单，返回新版本 |
| H5 | `GET /projects/{p}/revisions/{r}` | 加载清单和预览状态。还原上版时用历史内容发起一次新保存 |
| H4、H5 | `POST /projects/{p}/previews` | 传 revision 和 intentId，生成样片或复用同版结果 |
| H5 | `POST /projects/{p}/exports` | 传当前意图、已确认版本及预览引用，原子校验。创建或复用活动任务返回 202，复用成功产物返回 200 |
| H4、H5、H6 | `GET /media/{a}` | 校验归属和可用性，支持 Range。成片可设 `download=1` 提示下载 |
| H1、H6 | `DELETE /projects/{p}` | 二次确认后提交，202 表示已禁止业务访问并开始清理 |

## 3. 可联调样例

分析请求对应摄影课素材。`requiredKeyword` 为空时不设置强制原话。首次分析传 `baseIntentId=null`。

```json
{
  "assetId": "a1",
  "baseIntentId": null,
  "topic": "窗边布光",
  "targetSec": 45,
  "requiredKeyword": "阴天"
}
```

保存第 2 版的请求。项目首次创建草稿传 `baseRevision=0`。更换目标后仍使用项目最新版本号。字幕差异按本版范围完整提交，避免多次编辑后旧条目残留。

```json
{
  "baseRevision": 1,
  "intentId": "i1",
  "firstSentenceId": "s18",
  "lastSentenceId": "s26",
  "captionOverrides": [{"cueId": "c23", "text": "让侧光照进来"}],
  "layout": "contain"
}
```

确认导出请求。服务端验证版本仍为当前版本、预览属于该版、渲染配置一致且仍有效。任务完成前不显示下载。

```json
{
  "revision": 2,
  "intentId": "i1",
  "previewArtifactId": "pv2",
  "confirmed": true
}
```

## 4. 并发与错误处理

- **校验文件。** H5 在 Web Worker 中分块计算整份文件的 SHA-256，创建时和长度一起绑定。重选后先比对摘要和长度，两者一致才取偏移续传。冻结时服务端重算摘要，失败返回 `422 FILE_MISMATCH` 并隔离残片。上传会话过期返回 410，在项目有效期内可重新创建。创建响应丢失时从项目详情取活动会话。项目只允许一份活动上传。
- **校验重放。** 创建项目、冻结素材、分析、保存、预览、导出及重试的业务请求发送 `Idempotency-Key`。同账号同路径同键同内容在重新校验权限和生命周期后返回原响应，同键异内容返回 409。tus 按协议处理偏移。
- **校验意图与版本。** 改目标须匹配 `baseIntentId`。保存、预览、导出均在事务中比对当前意图和项目最新版本，冲突返回 `409 INTENT_CONFLICT` 或 `409 REVISION_CONFLICT`。保存另校验当前转写及原话约束，缺词返回 `422 KEYWORD_MISSING`。预览和导出要求版本本身也属于当前意图。历史内容可读，回改必须按新条件重验并另存。旧任务只写自身结果，不改变当前指针。
- **防重复导出。** 在数据库按项目、版本、产物类型和输出配置摘要约束最多一条排队、运行中或已成功的记录。不同请求键并发也复用同一任务。预览和导出分别去重，失败或取消后才释放该约束。导出重试必须仍符合当前版本、确认和样片条件。确认缺失返回 422，样片不匹配返回 409。已确认且在执行中的导出按原版本完成。
- 前台有活动任务时每 2 秒查询一次，长任务退到 5 秒，后台暂停轮询，回前台刷新项目。网络中断不意味着服务端失败。
- 业务错误统一返回 `code, message, retryable, traceId`。401 要求重新登录。404 对不存在和无权访问使用同一响应。413 超限，415 格式不支持，422 时间范围或参数无效，429 配额不足，503 服务暂不可用。异步失败在任务详情里返回具体原因。当前本机原型已在每个响应返回 `X-Trace-Id`，错误 `detail` 包含 `traceId`（校验错误为 `code=VALIDATION_ERROR` 并附带 `errors`），任务创建与重试会把触发请求的追踪号写入任务记录，并通过任务查询的 `traceId` 返回。

## 5. 本机原型外置字幕接口（`/api/local`）

- `GET /api/local/projects/{p}/revisions/{r}/subtitles.srt`：下载指定已保存版本的外置 SRT 字幕（`text/srt; charset=utf-8`，`Content-Disposition: attachment; filename="cutflow-v{r}.srt"`，`Cache-Control: no-store`）。
- 字幕来源与硬字幕渲染完全相同：由该版本 `edit.captions` 经 `render_spec` 与 `project_cues` 按 `inMs/outMs` 裁切投影后格式化，包含已保存的字幕修改（`captionOverrides`），时间从片段开头 `00:00:00,000` 起算；与 ASS 硬字幕只相差 ASS 自身的厘秒（10 ms）向下取整。
- 文本做 HTML 实体转义（`<`、`>`、`&`）避免被播放器当作内联样式标签解析；不输出未保存的页面草稿。
- 鉴权、账号隔离与生命周期与读取版本一致：需要登录态时校验会话；非本人项目、非活动状态（删除中/已删除/已过期）或版本不存在均返回 404；历史旧版本仍可下载。当前版本内容损坏导致无法生成字幕时返回 `409 SUBTITLE_UNAVAILABLE`。下载 SRT 不要求先确认样片或完成导出。

## 6. 本机原型字幕样式、关键词高亮与导入转码指引（`portrait-v3`）

- 保存版本请求 `POST /api/local/projects/{p}/revisions` 与片段校验请求 `POST /api/local/edit/validate` 新增可选字段：
  - `style`：`'standard' | 'bold' | 'minimal'`，默认 `'standard'`。`bold` 为 21 号加粗描边白字，`minimal` 为 15 号半透明底条小字；其他值返回 `422 INVALID_STYLE`。
  - `highlightWords`：字符串数组，默认 `[]`，最多 20 个去重后非空词，每词 1–20 字符且不含换行/空字符，超出或类型不符返回 `422 INVALID_HIGHLIGHTS`。
- 版本文档 `edit` 仅在非默认值时写入 `style`（非 `'standard'`）与 `highlightWords`（非空），并在对应 `edit.captions[i]` 写入字面匹配的字符下标区间 `highlights`（合并重叠区间，`[start, end)` 半开区间）。`restore`（还原历史版本）会把被还原版本的 `style` 和 `highlightWords` 一并带入新版本。
- 迁移与兼容：旧版（无 `style`/`highlightWords` 字段）存储文档在读取、`render_spec` 渲染与 `restore` 时均回落为 `standard` 且无高亮，无需数据库迁移或重写旧文档；ASS 高亮以 `{\1c&H00D7FF}` 覆盖并在高亮段结束处恢复 `{\1c&Hffffff}`，用户原文中的 `{`、`}` 与反斜杠仍按 `ass_text` 转义；换行只在字素簇边界断行，ASS 控制标签不会触发文本重排或注入。`subtitles.srt` 不包含颜色标签。
- 当前 `renderVersion` 为 `'portrait-v3'`（此前为 `'portrait-v2'`）。任务创建与重试始终以当前版本写入载荷与去重键；旧 `portrait-v2` 样片/成片的查询结果 `renderVersionCompatible=false`，以其确认导出返回 `409 PREVIEW_VERSION_MISMATCH`；旧版本任务由 `portrait-v3` worker 领取时以 `RENDER_VERSION_MISMATCH` 失败，重试后切换到 `portrait-v3`。
- 导入转码指引：以下上传拒绝的 `422` 响应 `detail` 在原有 `{code, message}` 基础上附带可选转码指引（不会替代 `code`/`message`）：
  - 适用 `code`：`CODEC_UNSUPPORTED`（含 HEVC/H.265、带 HDR 标记的非 H.264 编码等，前提是输入确有音轨与视频轨）、`HDR_UNSUPPORTED`（使用 `zscale=tin=smpte2084:min=bt2020nc:pin=bt2020:t=linear:npl=100,tonemap=tonemap=hable:desat=0,zscale=p=bt709:t=bt709:m=bt709:r=tv,format=yuv420p` 做 HDR→SDR 映射）、`DIMENSION_UNSUPPORTED`（等比缩至长边 ≤1920、短边 ≤1080）、`SIZE_UNSUPPORTED`（限制 1080p 并以 CRF 23 编码）。`DURATION_UNSUPPORTED`、`CONTAINER_UNSUPPORTED`、`PROBE_FAILED`、`STREAM_UNSUPPORTED`、`INVALID_METADATA` 不附命令。
  - 字段：`transcodeHint`（说明文案）、`ffmpegArgs`（参数数组，含占位符 `'input.mp4'`、`'cutflow-input.mp4'`）、`ffmpegCommand`（POSIX shell 引号转义字符串）与 `powershellCommand`（PowerShell 单引号转义字符串，已用 `pwsh` 实调子进程验证参数数组完全还原）。服务端只在拒绝响应中生成命令文本，**不执行转码、不保存转码后的文件**，也不在返回中暴露临时上传目录路径。
