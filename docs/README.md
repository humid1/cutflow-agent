# 剪序 · 规划导航

调研日期为 2026-12-15，面向立项评审。文中的“首版”指邀请制试用版本。数字均为设计参数、演算示例或待测目标，产品资料仅用于核实公开能力。

**用一个例子读完本方案。** 创作者上传 12 分钟的手机摄影课，输入“剪一段约 45 秒的窗边布光教程，保留阴天的前提”。系统给出原片 02:10–02:55 和选段依据。用户回听前一句，修正字幕里的“侧光”，预览后确认导出。若找不到前提，系统要说明缺了什么。

| 顺序 | 文档 | 要做的决定 |
| --- | --- | --- |
| 01 | [调研与取舍](01-research.md) | 先做哪类剪辑，证据能支持什么 |
| 02 | [产品定义](02-product.md) | 谁来用，哪些功能列入首版 |
| 03 | [H5 页面与交互](03-h5.md) | 手机用户在哪一步检查原话、改动和成片 |
| 04 | [Agent 与剪辑清单](04-agent.md) | 模型能做什么，时间码如何验证 |
| 05 | [架构与运行边界](05-architecture.md) | 任务如何恢复，素材怎样隔离和删除 |
| 06 | [接口与数据约定](06-api.md) | H5、后端和执行器如何协作 |
| 07 | [交付与验收](07-delivery.md) | 如何排期、计量成本和判断是否开放试用 |

## 审计入口

1. [第一轮 · 需求和交互](audits/01-product.md)
2. [第二轮 · 技术和异常路径](audits/02-technical.md)
3. [第三轮 · 交付和一致性](audits/03-release.md)

附加实现文档：[字错率评测工具三轮自查](audits/04-asr-evaluation.md)。

审片保护：[编辑保护三轮自查](audits/05-draft-protection.md)。

选段与回听：[手选与上下文回听三轮自查](audits/06-selection-review.md)。

移动端适配：[H5 窄屏与输入适配三轮自查](audits/07-mobile-review.md)。

候选重排：[候选池去重三轮自查](audits/08-rerank-diversity.md)。

字幕排版：[长字幕换行三轮自查](audits/09-caption-layout.md)。

渲染交付：[版本混部与字幕一致性三轮自查](audits/10-render-delivery.md)。

数据安全：[本机数据安全与异常恢复三轮自查](audits/11-local-recovery.md)。

实现进展：[项目生命周期基础与删除入口阻断项](project-lifecycle-implementation.md)。

后续完善：[后续完善与新增功能盘点](remaining-improvements.md)。

迭代规划：[后续里程碑、验收与三轮自查](next-iteration-plan.md)。

上传备份完整性：[实施计划与验收边界](upload-backup-integrity-plan.md) · [三轮审计](audits/19-upload-backup-integrity.md)。

上传放弃恢复：[实施计划](upload-discard-recovery-plan.md) · [三轮审计](audits/20-upload-discard-recovery.md)。

渲染升级后的任务重试：[实施计划](retry-version-upgrade-plan.md) · [三轮审计](audits/21-retry-version-upgrade.md)。

H5 会话切换与写入隔离：[实施计划](session-write-fence-plan.md) · [三轮审计](audits/22-session-write-fence.md)。

H5 上传续传与存储故障：[实施计划](upload-resume-browser-plan.md) · [三轮审计](audits/23-upload-resume-browser.md)。

同账号并发上传协调：[实施计划](concurrent-upload-plan.md) · [三轮审计](audits/24-concurrent-upload.md)。

项目操作未知结果核对：[实施计划](project-request-recovery-plan.md) · [三轮审计](audits/25-project-request-recovery.md)。

选段键盘与状态反馈：[实施计划](h5-keyboard-selection-plan.md) · [三轮审计](audits/26-h5-keyboard-selection.md)。

备份任务归属：[实施计划](backup-job-ownership-plan.md) · [三轮审计](audits/27-backup-job-ownership.md)。

备份任务关联诊断：[实施计划](backup-job-diagnostics-plan.md) · [三轮审计](audits/28-backup-job-diagnostics.md)。

锁定恢复目录诊断：[实施计划](locked-restore-job-diagnostics-plan.md) · [三轮审计](audits/29-locked-restore-job-diagnostics.md)。

已有备份任务诊断：[实施计划](archived-backup-job-diagnostics-plan.md) · [三轮审计](audits/30-archived-backup-job-diagnostics.md)。

未完成上传前缀完整性：[实施计划](upload-prefix-integrity-plan.md) · [三轮审计](audits/31-upload-prefix-integrity.md)。

上传完整性故障定位：[实施计划](upload-integrity-diagnostics-plan.md) · [三轮审计](audits/32-upload-integrity-diagnostics.md)。

清理确认令牌输入：[实施计划](cleanup-token-input-plan.md) · [三轮审计](audits/33-cleanup-token-input.md)。

清理一致性受阻诊断：[实施计划](cleanup-consistency-diagnostics-plan.md) · [三轮审计](audits/34-cleanup-consistency-diagnostics.md)。

无法归属记录与清理屏障：[实施计划](cleanup-unattributed-diagnostics-plan.md) · [三轮审计](audits/35-cleanup-unattributed-diagnostics.md)。

执行列表完整性：[实施计划](execution-list-integrity-plan.md) · [三轮审计](audits/36-execution-list-integrity.md)。

已确认执行的备份恢复：[实施计划](confirmed-execution-backup-plan.md) · [三轮审计](audits/37-confirmed-execution-backup.md)。

H5 项目目标编辑保护：[实施计划](h5-intent-edit-safety-plan.md) · [三轮审计](audits/38-h5-intent-edit-safety.md)。

H5 项目请求恢复线索持久化：[实施计划](h5-project-request-persistence-plan.md) · [三轮审计](audits/39-h5-project-request-persistence.md)。

H5 后退缓存恢复与未保存输入保护：[实施计划](h5-bfcache-resume-plan.md) · [三轮审计](audits/40-h5-bfcache-resume.md)。

H5 历史版本对比预览与按版本字幕下载：[实施计划](h5-history-compare-plan.md) · [三轮审计](audits/41-h5-history-compare.md)。

H5 草稿对比、候选并排回听与导出字幕预览：[实施计划](h5-review-enhancements-plan.md) · [三轮审计](audits/42-h5-review-enhancements.md)。

安全进展：[认证与资源归属原语及接入条件](auth-implementation.md)。

任务进展：[本机任务重试基础](job-retry-implementation.md)。

选段校验：[必含原话预检查实现与边界](keyword-check-implementation.md)。

语音验证：[真实模型与公开语音链路冒烟记录](real-speech-verification.md)。

句界探索：[词级时间戳可行性检查](word-timing-investigation.md)。

评测工具：[转写字错率单样本与多样本计算](asr-evaluation.md)；[第三批评测、证据核验与人工计时工具](evaluation-toolkit.md)。

## 立项时优先验证

| 当前假设 | 需要的证据 | 推翻后的选择 |
| --- | --- | --- |
| 首批用户有普通话单人口播长素材 | 访谈时请创作者展示最近 3 个实际任务，记录找片段、审片和返工时间 | 若多数是商品混剪，重新定义素材库和镜头匹配需求 |
| 用户愿把授权视频传到受控服务端 | 记录拒传原因、典型文件体积和上传网络 | 对隐私敏感的团队先验证内网部署，弱网场景保留桌面上传入口 |
| 用户更在乎原意和省时 | 与用户惯用方式做交叉试剪，记录保留条件、人工耗时和拒用原因 | 若只需要批量切静音，先验证规则工具，缩减语义编排 |
| 能提供一台可测机器和授权样本 | 登记硬件、可用模型、字体许可、样片范围与保留期限 | 用合成素材验证协议和时间线，真实质量结论暂缓 |

发生冲突时，业务边界看 02，清单与时间单位看 04，HTTP 约定看 06，验收口径看 07。变更任一项都需复核相邻文档和对应测试。
