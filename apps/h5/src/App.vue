<script setup lang="ts">
import { ref, computed, watch, onBeforeUnmount, onMounted, nextTick } from 'vue'

type Sentence = { id: string; startMs: number; endMs: number; text: string }
type Candidate = { firstSentenceId: string; lastSentenceId: string; inMs: number; outMs: number; reason: string; evidenceSentenceIds: string[]; warnings: string[]; topicEvidenceSentenceIds?: string[]; keywordEvidenceSentenceIds?: string[]; topicMatch?: 'exact' | 'clues' }
type Diagnostics = { code: string; suggestions: { sentenceId: string; startMs: number; endMs: number; text: string }[]; scanTruncated: boolean }
type Ranking = { mode: 'rules' | 'model' | 'rules_fallback' }
type AnalysisContext = { uploadId: string; topic: string; targetSec: number; requiredKeyword: string }
type ProjectSummary = { id: string; topic: string; revision: number; targetSec: number; updatedAt: number | null; expiresAt: number | null }
type DeletionReceipt = { id: string; startedAt: number; state: 'CLEANING' | 'RESIDUAL_REVIEW'; blocker?: 'UNCONFIRMED_EXECUTION' | 'DIAGNOSTICS_UNAVAILABLE' | 'CONSISTENCY_REVIEW'; lastAttempt?: { reason: string; observedAt: number } }
const cleanupAttemptMessage: Record<string, string> = {
  CONFIGURATION_REQUIRED: '执行器配置不完整',
  ARTIFACT_DIRECTORY_UNAVAILABLE: '产物目录不可用',
  UNCONFIRMED_EXECUTION: '等待任务退出确认',
  CONSISTENCY_REVIEW: '数据归属或引用需核验',
  ARTIFACTS_REMAIN: '部分任务文件尚未清理',
  UPLOAD_CLEANUP_PENDING: '素材清理尚未完成',
  PROJECT_CLEANUP_PENDING: '项目清理尚未完成',
  CLEANUP_ERROR: '清理执行出错',
}
type RevisionSummary = { revision: number; inMs: number; outMs: number; layout: string; restorable: boolean; restoredFromRevision: number | null }
type RevisionCaption = { id: string; startMs: number; endMs: number; text: string }
type RevisionDocument = {
  revision: number
  intentId: string
  restorable: boolean
  restoredFromRevision: number | null
  sourceFirst: string
  sourceLast: string
  inMs: number
  outMs: number
  durationMs: number
  layout: string
  style: string
  highlightWords: string[]
  captions: RevisionCaption[]
}
type CaptionDiffRow = {
  key: string
  state: 'same' | 'changed' | 'removed' | 'added'
  label: string
  before: RevisionCaption | null
  after: RevisionCaption | null
}
type SavedSubtitleRow = {
  index: number
  id: string
  startMs: number
  endMs: number
  durationMs: number
  chars: number
  units: number
  estimatedLines: number
  shrinksFont: boolean
  text: string
  warnings: string[]
  invalid: boolean
}
const topic = ref('')
const keyword = ref('')
const duration = ref(45)
const transcript = ref('')
const candidates = ref<Candidate[] | null>(null)
const searchStatus = ref('')
const editorHeading = ref<HTMLElement | null>(null)
watch(candidates, () => { searchStatus.value = '' }, { flush: 'sync' })
const diagnostics = ref<Diagnostics | null>(null)
const rerankConfigured = ref(false)
const useLocalModel = ref(false)
const rankingMessage = ref('')
const error = ref('')
const busy = ref(false)
const submittedSentences = ref<Sentence[]>([])
const mediaUrl = ref('')
const video = ref<HTMLVideoElement | null>(null)
const videoFileInput = ref<HTMLInputElement | null>(null)
const selectedFile = ref<File | null>(null)
const selectedDuration = ref<number | null>(null)
const selectedSizeError = computed(() => selectedFile.value && (selectedFile.value.size < 1 || selectedFile.value.size > 1024 ** 3)
  ? '文件大小需大于 0 且不超过 1 GiB，请重新选择。' : '')
const selectedSize = computed(() => selectedFile.value ? `${selectedFile.value.size.toLocaleString()} 字节（${(selectedFile.value.size / 1024 ** 2).toFixed(2)} MiB）` : '')
const uploadBusy = ref(false)
const uploadAuthorized = ref(false)
const uploadMessage = ref('')
const uploadStorageWarning = ref('')
const uploadTranscode = ref<{ hint: string; command: string; powershell: string } | null>(null)
const transcodeShell = ref<'bash' | 'powershell'>('bash')
const transcodeCopyState = ref('')
const transcodeCommandText = computed(() => uploadTranscode.value
  ? (transcodeShell.value === 'powershell' ? uploadTranscode.value.powershell : uploadTranscode.value.command) : '')
const transcodeBox = ref<HTMLTextAreaElement | null>(null)
const uploadProgress = ref(0)
const uploadedId = ref('')
const sourceUrl = computed(() => uploadedId.value ? `/api/local/uploads/${uploadedId.value}/media` : mediaUrl.value)
const sourceError = ref('')
const contextPlaybackEnd = ref<number | null>(null)
const contextPlaybackMessage = ref('')
let contextPlaybackGeneration = 0
watch(sourceUrl, () => { sourceError.value = ''; selectedDuration.value = null; contextPlaybackEnd.value = null; contextPlaybackMessage.value = ''; contextPlaybackGeneration++; clearCandidateCompare() })
const analysisJob = ref('')
const analysisJobStatus = ref('')
const analysisWarning = ref('')
watch(analysisJob, () => { analysisJobStatus.value = ''; analysisWarning.value = '' }, { flush: 'sync' })
const analysisState = ref('')
const analysisBusy = ref(false)
const restoreJobId = ref('')
const recoveredAnalysis = ref<{ transcript: { sentences: Sentence[] }; candidates: Candidate[]; diagnostics?: Diagnostics | null; ranking?: Ranking; warnings?: string[]; context: AnalysisContext } | null>(null)
let analysisGeneration = 0
let analysisTimer: number | undefined
let analysisInputSnapshot = 0
let analysisEditSnapshot = 0
let pendingAnalysis: { key: string; body: string } | null = null
const pendingRetries = new Map<string, { key: string; body: string }>()
const firstId = ref('')
const lastId = ref('')
const layout = ref('contain')
const captionStyle = ref('standard')
const highlightInput = ref('')
const captionEdits = ref<Record<string, string>>({})
const selectedRange = computed(() => {
  const sentences = submittedSentences.value
  const first = sentences.findIndex(s => s.id === firstId.value)
  const last = sentences.findIndex(s => s.id === lastId.value)
  if (first < 0 || last < 0 || first > last) return { valid: false, message: '请选择顺序正确的首尾句。', outsideEdits: 0 }
  const startMs = sentences[first]!.startMs
  const endMs = sentences[last]!.endMs
  const durationMs = endMs - startMs
  const outsideEdits = sentences.filter((s, i) => (i < first || i > last) &&
    captionEdits.value[s.id] !== undefined && captionEdits.value[s.id] !== s.text).length
  if (durationMs < 20000 || durationMs > 75000) {
    return { valid: false, startMs, endMs, durationMs, outsideEdits, message: '片段时长需在 20 至 75 秒之间。' }
  }
  const differenceMs = durationMs - duration.value * 1000
  return { valid: true, startMs, endMs, durationMs, outsideEdits,
    message: Math.abs(differenceMs) > 5000 ? `与目标相差 ${secondsText(Math.abs(differenceMs))} 秒，请检查切点。` : '' }
})
const keywordCheckState = ref<'idle' | 'checking' | 'matched' | 'missing' | 'error'>('idle')
const canSaveSelection = computed(() => selectedRange.value.valid && (!keyword.value || keywordCheckState.value === 'matched'))
const editorMatchesSaved = computed(() => {
  const project = localProject.value
  const doc = baselineEdit.value
  if (!project || !project.hasCurrentRevision) return false
  if (selectedRange.value.outsideEdits > 0) return false
  if (!doc || doc.revision !== project.revision || doc.projectId !== project.id) {
    return savedEditVersion === editVersion
  }
  if (doc.sourceFirst !== firstId.value || doc.sourceLast !== lastId.value ||
      doc.layout !== layout.value || doc.style !== captionStyle.value ||
      doc.highlightWords.join('\n') !== parsedHighlightWords().join('\n')) return false
  const draft = draftRevisionDocument()
  if (!draft || draft.captions.length !== doc.captions.length) return false
  return doc.captions.every((cap, idx) => draft.captions[idx]!.id === cap.id && draft.captions[idx]!.text === cap.text &&
                                        draft.captions[idx]!.startMs === cap.startMs && draft.captions[idx]!.endMs === cap.endMs)
})
const hasUnsavedEditChanges = computed(() => !!localProject.value && firstId.value ? !editorMatchesSaved.value : false)
let keywordCheckGeneration = 0
let keywordCheckTimer: number | undefined
let keywordCheckController: AbortController | null = null
const validation = ref('')
const validationError = ref('')
const validating = ref(false)
const localProject = ref<{ id: string; intentId: string; revision: number; hasCurrentRevision: boolean; expiresAt?: number | null } | null>(null)
const editingIntent = ref(false)
const intentTopic = ref('')
const intentKeyword = ref('')
const intentDuration = ref(45)
const intentMessage = ref('')
const saving = ref(false)
const saveMessage = ref('')
const restoreId = ref('')
const restoreMessage = ref('')
const projects = ref<ProjectSummary[]>([])
const projectsLoading = ref(false)
const projectsMore = ref(false)
const projectsMessage = ref('')
const deletions = ref<DeletionReceipt[]>([])
const deletionsMore = ref(false)
const deletionsLoading = ref(false)
const deletionMessage = ref('')
const deleteTarget = ref<ProjectSummary | null>(null)
const deleteBusy = ref(false)
const history = ref<RevisionSummary[]>([])
const historyLoading = ref(false)
const historyMore = ref(false)
const historyMessage = ref('')
const selectedHistory = ref(0)
let historyGeneration = 0
const compareBase = ref(0)
const compareTarget = ref(0)
const compareDocs = ref<Record<string, RevisionDocument>>({})
const compareLoading = ref(false)
const compareMessage = ref('')
let compareRequestGeneration = 0
const historySrtRevision = ref(0)
const historySrtMessage = ref('')
const historySrtError = ref(false)
const candidateCompare = ref<Candidate[]>([])
const candidateCompareMessage = ref('')
const candidatePlayingKey = ref('')
const candidateQueueActive = ref(false)
const candidateQueueIndex = ref(-1)
const candidateQueueDone = ref(false)
const layoutLabels: Record<string, string> = { contain: '完整画面，留边', cover: '居中裁切' }
const captionStyleLabels: Record<string, string> = { standard: '标准白字', bold: '醒目加粗', minimal: '轻量小字' }
const savedExportDoc = ref<RevisionDocument | null>(null)
const baselineEdit = ref<{ projectId: string; revision: number; sourceFirst: string; sourceLast: string; layout: string; style: string; highlightWords: string[]; captions: RevisionCaption[] } | null>(null)

function baselineFromEdit(projectId: string, revision: number, edit: any): boolean {
  const source = edit?.source
  if (!source || typeof source.inMs !== 'number' || typeof source.outMs !== 'number' || !Array.isArray(edit.captions)) return false
  baselineEdit.value = {
    projectId, revision,
    sourceFirst: String(source.firstSentenceId || ''), sourceLast: String(source.lastSentenceId || ''),
    layout: edit.layout, style: edit.style || 'standard',
    highlightWords: (edit.highlightWords || []).filter((w: string) => typeof w === 'string' && w.trim()),
    captions: edit.captions.map((c: any) => ({ id: c.id, startMs: c.startMs, endMs: c.endMs, text: c.text })),
  }
  return true
}
const savedExportDocLoading = ref(false)
const savedExportDocError = ref('')
let savedExportDocSerial = 0
function clearCandidateCompare() {
  candidateCompare.value = []
  candidateCompareMessage.value = ''
  candidatePlayingKey.value = ''
  candidateQueueActive.value = false
  candidateQueueIndex.value = -1
  candidateQueueDone.value = false
}

function candidateKey(item: Candidate): string {
  return `${item.inMs}-${item.outMs}-${item.firstSentenceId}-${item.lastSentenceId}`
}
function candidateLabel(item: Candidate): string {
  const index = candidates.value?.findIndex(entry => candidateKey(entry) === candidateKey(item)) ?? -1
  return index >= 0 ? `候选 ${index + 1}` : '对比片段'
}
function candidateIsCompared(item: Candidate): boolean {
  return candidateCompare.value.some(entry => candidateKey(entry) === candidateKey(item))
}
function candidateRangeSentences(item: Candidate): Sentence[] {
  const start = submittedSentences.value.findIndex(s => s.id === item.firstSentenceId)
  const end = submittedSentences.value.findIndex(s => s.id === item.lastSentenceId)
  return start < 0 || end < start ? [] : submittedSentences.value.slice(start, end + 1)
}
function normalizeForKeyword(value: string): string {
  return value.normalize('NFKC').toLowerCase().replace(/\s+/g, '')
}
function candidateKeywordPreview(item: Candidate): { keyword: string; matched: boolean | null } {
  const kw = keyword.value.trim()
  if (!kw) return { keyword: '', matched: null }
  const norm = normalizeForKeyword(kw)
  const matched = candidateRangeSentences(item).some(s => normalizeForKeyword(s.text).includes(norm))
  return { keyword: kw, matched }
}
function candidateDurationDelta(item: Candidate): string {
  const diff = (item.outMs - item.inMs) - duration.value * 1000
  if (Math.abs(diff) <= 5000) return `接近目标 ${duration.value} 秒`
  return `${diff > 0 ? '比目标长' : '比目标短'} ${secondsText(Math.abs(diff))} 秒`
}
function toggleCandidateCompare(item: Candidate) {
  candidateCompareMessage.value = ''
  candidateQueueDone.value = false
  const key = candidateKey(item)
  if (candidateIsCompared(item)) {
    candidateCompare.value = candidateCompare.value.filter(entry => candidateKey(entry) !== key)
    if (candidatePlayingKey.value === key || candidateQueueActive.value) stopCandidatePlayback('已调整对比列表并停止回听。')
    if (candidateCompare.value.length === 0) { candidateQueueIndex.value = -1; candidatePlayingKey.value = '' }
    return
  }
  if (candidateCompare.value.length >= 3) {
    candidateCompareMessage.value = '最多同时对比 3 个候选；请先移出一个候选再加入。'
    return
  }
  candidateCompare.value = [...candidateCompare.value, item]
}

watch([topic, keyword, duration, transcript], () => {
  clearCandidateCompare()
}, { flush: 'sync' })
watch(() => candidates.value === null ? 'null' : candidates.value.length, () => {
  if (!candidates.value) clearCandidateCompare()
})

function stopCandidatePlayback(message?: string) {
  contextPlaybackGeneration++
  if (video.value) video.value.pause()
  contextPlaybackEnd.value = null
  candidatePlayingKey.value = ''
  candidateQueueActive.value = false
  candidateQueueIndex.value = -1
  contextPlaybackMessage.value = message || '已停止回听。'
}

function startCandidateSegment(item: Candidate, queueActive: boolean, queueIndex: number) {
  const player = video.value
  if (!player) return
  const start = item.inMs / 1000
  const end = item.outMs / 1000
  candidatePlayingKey.value = candidateKey(item)
  try {
    player.currentTime = start
    contextPlaybackEnd.value = end
    contextPlaybackMessage.value = queueActive
      ? `对比连播 ${queueIndex + 1}/${candidateCompare.value.length}：正在播放 ${candidateLabel(item)}（原片 ${clock(start * 1000)}–${clock(end * 1000)}，切点内音频）`
      : `正在单独回听 ${candidateLabel(item)}（原片 ${clock(start * 1000)}–${clock(end * 1000)}）`
    const generation = contextPlaybackGeneration
    void player.play().catch(() => {
      if (generation !== contextPlaybackGeneration) return
      contextPlaybackMessage.value = '无法自动播放，请点击原片播放器的播放键；播放到本段结尾后会继续下一条对比候选。'
    })
  } catch {
    contextPlaybackEnd.value = null
    contextPlaybackMessage.value = '暂时无法定位，请等待原片加载后重试。'
  }
}

function playCandidateAlone(item: Candidate) {
  const player = video.value
  if (!player || sourceError.value) return
  const key = candidateKey(item)
  if (candidatePlayingKey.value === key && !player.paused) {
    stopCandidatePlayback('已暂停当前候选回听。')
    return
  }
  contextPlaybackGeneration++
  candidateQueueActive.value = false
  candidateQueueIndex.value = -1
  candidateQueueDone.value = false
  startCandidateSegment(item, false, 0)
}

function playCandidateQueue() {
  if (!video.value || sourceError.value || candidateCompare.value.length < 2) return
  stopCandidatePlayback()
  contextPlaybackGeneration++
  candidateQueueActive.value = true
  candidateQueueIndex.value = 0
  candidateQueueDone.value = false
  startCandidateSegment(candidateCompare.value[0]!, true, 0)
}

function advanceCandidateQueue(): boolean {
  if (!candidateQueueActive.value) return false
  const nextIndex = candidateQueueIndex.value + 1
  if (nextIndex < candidateCompare.value.length) {
    candidateQueueIndex.value = nextIndex
    startCandidateSegment(candidateCompare.value[nextIndex]!, true, nextIndex)
    return true
  }
  candidateQueueActive.value = false
  candidatePlayingKey.value = ''
  candidateQueueIndex.value = -1
  candidateQueueDone.value = true
  contextPlaybackMessage.value = `对比连播结束（已依次播放 ${candidateCompare.value.length} 个候选的切点内片段）。`
  return true
}
const previewState = ref('')
const previewJob = ref('')
const previewBusy = ref(false)
const previewReady = ref(false)
const previewJobStatus = ref('')
const previewCancelBusy = ref(false)
watch(previewJob, () => { previewJobStatus.value = '' }, { flush: 'sync' })
let previewGeneration = 0
let previewTimer: number | undefined
let savedEditVersion = -1
let pendingPreview: { key: string; body: string } | null = null
const exportJob = ref('')
const exportRevision = ref(0)
const exportState = ref('')
const exportReady = ref(false)
const subtitleDownloadBusy = ref(false)
const subtitleDownloadState = ref('')
const exportPlaybackError = ref(false)
const exportBusy = ref(false)
const exportJobStatus = ref('')
const exportCancelBusy = ref(false)
watch(exportJob, () => { exportJobStatus.value = ''; exportPlaybackError.value = false }, { flush: 'sync' })
let exportGeneration = 0
let exportTimer: number | undefined
let pendingExport: { key: string; body: string } | null = null
let pendingSave: { key: string; body: string } | null = null
let pendingCreate: { key: string; body: string } | null = null
let pendingRestore: { projectId: string; key: string; body: string } | null = null
let pendingIntent: { projectId: string; key: string; body: string } | null = null
let inputVersion = 0
let editVersion = 0
const recentProjectKey = 'cutflow.local.recentProject'
const recentAnalysisKey = 'cutflow.local.recentAnalysis'
const recentActivityKey = 'cutflow.local.recentActivity'
const sessionChangeKey = 'cutflow.local.sessionChange'
let sessionChannel: BroadcastChannel | null = null
let sessionReloading = false
let resumeEpoch = 0
const resumeChecking = ref(false)
const resumeMessage = ref('')
const resumeHeading = ref<HTMLElement | null>(null)
const resumeRetryButton = ref<HTMLButtonElement | null>(null)
let sessionIdentity: string | null | undefined = undefined
let sessionCheckSerial = 0
let projectCheckBusy = false
let projectCheckTimer: number | undefined
const authRequired = ref(false)
const authenticated = ref(false)
const authBusy = ref(false)
const invitation = ref('')
const authMessage = ref('')
const sessionReady = ref(false)
const sessionChecking = ref(false)
const sessionMessage = ref('')
type ProjectRequestKind = 'create' | 'save' | 'restore' | 'intent'
type ProjectRequestRecovery = { kind: ProjectRequestKind; key: string; projectId?: string }
const projectRequestLabels: Record<ProjectRequestKind, string> = {
  create: '创建项目', save: '保存片段', restore: '还原版本', intent: '更新目标'
}
const projectRequestRecovery = ref<ProjectRequestRecovery[]>([])
const projectRequestStorageWarning = ref('')
const projectRequestResults = ref<Record<string, { message: string; projectId?: string }>>({})
const projectRequestChecking = ref('')
const projectRequestStoragePrefix = 'cutflow.pending-project-requests.v1:'
let projectRequestStorageReadable = true
let projectRequestStorageSnapshot: string | null = null

function recoveryStorageKey(identity = sessionIdentity): string | null {
  return typeof identity === 'string' ? projectRequestStoragePrefix + identity : null
}
function recoveryEntryId(entry: ProjectRequestRecovery): string {
  return `${entry.kind}:${entry.projectId || ''}:${entry.key}`
}
function loadProjectRequestRecovery() {
  projectRequestRecovery.value = []
  projectRequestResults.value = {}
  projectRequestStorageReadable = true
  projectRequestStorageSnapshot = null
  const key = recoveryStorageKey()
  if (!key) return
  try {
    const raw = sessionStorage.getItem(key)
    if (raw === null) return
    const records: unknown = JSON.parse(raw)
    if (!Array.isArray(records) || records.length > 50) throw new Error('Invalid records')
    const valid = records.every((entry: unknown) => {
      if (!entry || typeof entry !== 'object' || Array.isArray(entry)) return false
      const value = entry as ProjectRequestRecovery
      return Object.keys(value).every(field => ['kind', 'key', 'projectId'].includes(field)) &&
        ['create', 'save', 'restore', 'intent'].includes(value.kind) &&
        typeof value.key === 'string' && /^[a-zA-Z0-9-]{1,128}$/.test(value.key) &&
        (value.kind === 'create' ? value.projectId === undefined :
          typeof value.projectId === 'string' && /^[a-f0-9]{32}$/.test(value.projectId))
    })
    if (!valid) throw new Error('Invalid records')
    projectRequestRecovery.value = records as ProjectRequestRecovery[]
    projectRequestStorageSnapshot = raw
  } catch {
    projectRequestStorageReadable = false
    projectRequestStorageWarning.value = '无法读取本标签页的请求恢复线索；项目修改请求会被阻止。恢复存储后请刷新并通过项目列表核对。'
  }
}
function persistProjectRequestRecovery(records: ProjectRequestRecovery[]): boolean {
  const key = recoveryStorageKey()
  if (!key) {
    projectRequestStorageWarning.value = '无法确定当前账号，项目操作未提交。请重新检查会话后重试。'
    return false
  }
  if (!projectRequestStorageReadable) {
    projectRequestStorageWarning.value = '无法验证本标签页的请求恢复线索；本次项目操作未提交。恢复存储后请刷新并通过项目列表核对。'
    return false
  }
  try {
    const previous = sessionStorage.getItem(key)
    if (previous !== projectRequestStorageSnapshot) {
      projectRequestStorageReadable = false
      projectRequestStorageWarning.value = '本标签页的恢复线索已被其他操作更改；本次项目操作未提交，请刷新后核对。'
      return false
    }
    const serialized = records.length ? JSON.stringify(records) : null
    if (serialized === null) sessionStorage.removeItem(key)
    else sessionStorage.setItem(key, serialized)
    if (sessionStorage.getItem(key) !== serialized) throw new Error('Recovery record verification failed')
    projectRequestStorageSnapshot = serialized
    projectRequestStorageWarning.value = ''
    return true
  } catch {
    let preserved = false
    try {
      if (sessionStorage.getItem(key) !== projectRequestStorageSnapshot) {
        if (projectRequestStorageSnapshot === null) sessionStorage.removeItem(key)
        else sessionStorage.setItem(key, projectRequestStorageSnapshot)
      }
      preserved = sessionStorage.getItem(key) === projectRequestStorageSnapshot
      if (!preserved) projectRequestStorageReadable = false
    } catch { projectRequestStorageReadable = false }
    projectRequestStorageWarning.value = preserved
      ? '无法保存并验证请求恢复线索；本次项目操作未提交，已有线索已保留。请释放浏览器存储空间后重试。'
      : '无法保存并验证请求恢复线索；本次项目操作未提交，也无法确认已有线索未被更改。请刷新后通过项目列表核对。'
    return false
  }
}
function rememberProjectRequest(kind: ProjectRequestKind, key: string, projectId?: string): boolean {
  const entry: ProjectRequestRecovery = projectId ? { kind, key, projectId } : { kind, key }
  const id = recoveryEntryId(entry)
  if (projectRequestRecovery.value.some(item => recoveryEntryId(item) === id)) {
    return persistProjectRequestRecovery(projectRequestRecovery.value)
  }
  if (projectRequestRecovery.value.length >= 50) {
    projectRequestStorageWarning.value = '请求恢复线索已达 50 条上限；本次项目操作未提交。请先核对或移除已有线索。'
    return false
  }
  const next = [...projectRequestRecovery.value, entry]
  if (!persistProjectRequestRecovery(next)) return false
  projectRequestRecovery.value = next
  return true
}
function forgetProjectRequest(entry: ProjectRequestRecovery): boolean {
  const id = recoveryEntryId(entry)
  const next = projectRequestRecovery.value.filter(item => recoveryEntryId(item) !== id)
  if (!persistProjectRequestRecovery(next)) return false
  projectRequestRecovery.value = next
  const remaining = { ...projectRequestResults.value }
  delete remaining[id]
  projectRequestResults.value = remaining
  return true
}
function forgetProjectRequestsForProject(projectId: string) {
  const next = projectRequestRecovery.value.filter(entry => entry.projectId !== projectId)
  if (next.length === projectRequestRecovery.value.length || !persistProjectRequestRecovery(next)) return
  projectRequestRecovery.value = next
  const retained = new Set(next.map(recoveryEntryId))
  projectRequestResults.value = Object.fromEntries(Object.entries(projectRequestResults.value).filter(([id]) => retained.has(id)))
}
function clearProjectRequestRecovery(keepIdentity?: string) {
  projectRequestRecovery.value = []
  projectRequestResults.value = {}
  try {
    const keep = keepIdentity ? recoveryStorageKey(keepIdentity) : null
    for (let index = sessionStorage.length - 1; index >= 0; index--) {
      const key = sessionStorage.key(index)
      if (key?.startsWith(projectRequestStoragePrefix) && key !== keep) sessionStorage.removeItem(key)
    }
  } catch { /* Inaccessible browser storage cannot be cleaned by this page. */ }
}
async function checkProjectRequest(entry: ProjectRequestRecovery) {
  const id = recoveryEntryId(entry)
  if (projectRequestChecking.value) return
  projectRequestChecking.value = id
  const controller = new AbortController()
  const timeout = window.setTimeout(() => controller.abort(), 10000)
  try {
    const params = new URLSearchParams({ kind: entry.kind })
    if (entry.projectId) params.set('projectId', entry.projectId)
    const response = await apiFetch(`/api/local/project-request-status?${params}`, {
      headers: { 'Idempotency-Key': entry.key }, cache: 'no-store', signal: controller.signal
    })
    if (!response.ok) throw new Error('查询失败，请检查本地服务后重试。')
    const result = await response.json()
    if (result?.state === 'unknown') {
      projectRequestResults.value = { ...projectRequestResults.value, [id]: {
        message: '暂未查到已提交记录；请求可能仍在处理、已删除、已过期或不可访问，请稍后重查。'
      } }
    } else if (result?.state === 'committed' && typeof result.projectId === 'string' &&
               /^[a-f0-9]{32}$/.test(result.projectId) && (!entry.projectId || result.projectId === entry.projectId) &&
               (entry.kind !== 'save' && entry.kind !== 'restore' || Number.isSafeInteger(result.revision) && result.revision > 0) &&
               (entry.kind !== 'intent' || typeof result.intentId === 'string' && /^[a-f0-9]{32}$/.test(result.intentId))) {
      const version = entry.kind === 'save' || entry.kind === 'restore' ? `，生成第 ${result.revision} 版` : ''
      projectRequestResults.value = { ...projectRequestResults.value, [id]: {
        message: `该请求已提交${version}。项目可能已发生后续变化，可读取当前项目核对。`, projectId: result.projectId
      } }
    } else throw new Error('查询结果格式异常，请稍后重试。')
  } catch {
    projectRequestResults.value = { ...projectRequestResults.value, [id]: { message: '查询失败，请检查本地服务后重试。' } }
  } finally { window.clearTimeout(timeout); projectRequestChecking.value = '' }
}
function dismissProjectRequest(entry: ProjectRequestRecovery) {
  if (!window.confirm('移除后将无法用这条线索查询；请求仍可能已经提交。继续吗？')) return
  if (!forgetProjectRequest(entry) && projectRequestStorageReadable) {
    projectRequestStorageWarning.value = '无法确认线索已移除；现有请求记录仍保留，请检查浏览器存储后重试。'
  }
}
function openRecoveredProject(entry: ProjectRequestRecovery) {
  const id = projectRequestResults.value[recoveryEntryId(entry)]?.projectId
  if (id) openProject(id)
}
function hasOtherProjectRequest(kind: ProjectRequestKind, key?: string, projectId?: string): boolean {
  return projectRequestRecovery.value.some(entry =>
    (projectId ? entry.projectId === projectId : entry.kind === 'create') &&
    !(entry.kind === kind && entry.key === key))
}

function csrfToken() {
  const match = document.cookie.match(/(?:^|; )cutflow_csrf=([^;]+)/)
  return match ? decodeURIComponent(match[1]) : ''
}

async function apiFetch(input: RequestInfo | URL, init?: RequestInit) {
  const method = (init?.method || 'GET').toUpperCase()
  const headers = new Headers(init?.headers)
  if (typeof sessionIdentity === 'string') headers.set('X-Cutflow-Expected-Account', sessionIdentity)
  if (!['GET', 'HEAD', 'OPTIONS'].includes(method)) {
    const token = csrfToken()
    if (token) headers.set('X-Cutflow-CSRF', token)
  }
  const response = await fetch(input, { ...init, headers, credentials: 'same-origin' })
  if (sessionReloading) throw new Error('Session is changing')
  if (response.headers.get('X-Cutflow-Session-Changed') === '1') {
    reloadAfterExternalSessionChange()
    throw new Error('Session changed')
  }
  if (response.status === 401) {
    authRequired.value = true
    authenticated.value = false
  } else if (sessionIdentity !== undefined && sessionIdentity !== null) {
    const responseAccount = response.headers.get('X-Cutflow-Account')
    if ((responseAccount && responseAccount !== sessionIdentity) ||
        (response.ok && !responseAccount && sessionIdentity !== 'local')) {
      reloadAfterExternalSessionChange()
      throw new Error('Session changed')
    }
  }
  return response
}

async function checkSession(): Promise<boolean> {
  const serial = ++sessionCheckSerial
  const controller = new AbortController()
  const timeout = window.setTimeout(() => controller.abort(), 10000)
  try {
    const response = await fetch('/api/local/session', { credentials: 'same-origin', cache: 'no-store', signal: controller.signal })
    if (!response.ok) throw new Error('Session service unavailable')
    const session = await response.json()
    if (serial !== sessionCheckSerial || sessionReloading) return false
    if (typeof session.authRequired !== 'boolean' || typeof session.authenticated !== 'boolean') throw new Error('Invalid session response')
    const required = session.authRequired
    const signedIn = session.authenticated
    const account = signedIn && typeof session.accountId === 'string' && /^[a-f0-9]{32}$/.test(session.accountId)
      ? session.accountId : null
    if ((signedIn && (!required || account === null))) throw new Error('Invalid session identity')
    const identity = required ? account : 'local'
    if (sessionIdentity !== undefined && identity !== sessionIdentity) {
      reloadAfterExternalSessionChange()
      return false
    }
    sessionIdentity = identity
    authRequired.value = required
    authenticated.value = required && account !== null
    sessionMessage.value = ''
    return true
  } catch {
    if (serial === sessionCheckSerial && !sessionReady.value) sessionMessage.value = '无法确认会话状态，请检查本地服务后重试。'
    return false
  } finally { window.clearTimeout(timeout) }
}

async function initializeSession() {
  if (sessionChecking.value || sessionReloading) return
  sessionChecking.value = true
  sessionMessage.value = ''
  try {
    if (!(await checkSession())) return
    loadProjectRequestRecovery()
    sessionReady.value = true
    if (!authRequired.value || authenticated.value) await startWorkspace()
  } finally { sessionChecking.value = false }
}

function onSessionVisibilityChange() {
  if (document.visibilityState === 'hidden' && contextPlaybackEnd.value !== null && video.value && !video.value.paused) {
    contextPlaybackGeneration++
    video.value.pause()
    candidateQueueActive.value = false
    candidatePlayingKey.value = ''
    contextPlaybackMessage.value = '页面进入后台，回听已暂停；返回后可在播放器继续。'
  }
  if (sessionReady.value && document.visibilityState === 'visible' && !sessionReloading &&
      !document.documentElement.hasAttribute('data-cutflow-resume')) {
    void checkSession()
    void verifyCurrentProject()
  }
}

let captionViewportFrame = 0
function keepCaptionVisible() {
  window.cancelAnimationFrame(captionViewportFrame)
  captionViewportFrame = window.requestAnimationFrame(() => {
    const viewport = window.visualViewport
    const input = document.activeElement
    if (!viewport || viewport.scale !== 1 || !(input instanceof HTMLInputElement) || !input.matches('.caption-row input')) return
    const rect = input.getBoundingClientRect()
    const top = viewport.offsetTop + 12
    const bottom = viewport.offsetTop + viewport.height - 12
    const shift = rect.bottom > bottom ? rect.bottom - bottom : rect.top < top ? rect.top - top : 0
    if (shift) window.scrollBy({ top: shift, behavior: 'auto' })
  })
}

function clearRecentSessionReferences() {
  try {
    localStorage.removeItem(recentProjectKey)
    localStorage.removeItem(recentAnalysisKey)
    localStorage.removeItem(recentActivityKey)
  } catch { /* The server remains the source of truth. */ }
  syncDeepLink()
}

function readDeepLink() {
  try {
    const validId = (value: string | null | undefined) => value && /^[a-f0-9]{32}$/.test(value) ? value : undefined
    const params = new URLSearchParams(window.location.search)
    const projectPath = /^\/p\/([a-f0-9]{32})(?:\/|$)/.exec(window.location.pathname)
    const analysisPath = /^\/analysis\/([a-f0-9]{32})(?:\/|$)/.exec(window.location.pathname)
    return {
      projectId: validId(params.get('project')) ?? validId(projectPath?.[1]),
      analysisId: validId(params.get('analysis')) ?? validId(analysisPath?.[1]),
    }
  } catch {
    return {}
  }
}

function syncDeepLink(projectId?: string, analysisId?: string) {
  try {
    const url = new URL(window.location.href)
    if (/^\/(?:p|analysis)\//.test(url.pathname)) url.pathname = '/'
    if (projectId) url.searchParams.set('project', projectId)
    else url.searchParams.delete('project')
    if (analysisId) url.searchParams.set('analysis', analysisId)
    else url.searchParams.delete('analysis')
    window.history.replaceState(null, '', url.pathname + url.search + url.hash)
  } catch { /* URL synchronization is optional. */ }
}

function reloadAfterExternalSessionChange(preserveRecovery = false) {
  if (sessionReloading) return
  sessionReloading = true
  if (!preserveRecovery) clearProjectRequestRecovery()
  clearRecentSessionReferences()
  window.removeEventListener('beforeunload', warnBeforeUnload)
  window.location.reload()
}

function onSessionStorageChange(event: StorageEvent) {
  if (event.key === sessionChangeKey && event.newValue !== null) reloadAfterExternalSessionChange()
}

function onPageHide(event: PageTransitionEvent) {
  if (!event.persisted) return
  resumeEpoch++
  resumeChecking.value = false
  resumeMessage.value = ''
  // Synchronous DOM change: the browser must cache the covered workspace.
  document.documentElement.setAttribute('data-cutflow-resume', '')
}

async function resumeCachedWorkspace() {
  if (sessionReloading) return
  const epoch = ++resumeEpoch
  resumeChecking.value = true
  resumeMessage.value = ''
  await nextTick()
  resumeHeading.value?.focus()
  try {
    if (!sessionReady.value) {
      reloadAfterExternalSessionChange(true)
      return
    }
    if (!(await checkSession())) throw new Error('Session verification failed')
    const project = localProject.value
    if (project) {
      const controller = new AbortController()
      const timeout = window.setTimeout(() => controller.abort(), 10000)
      try {
        const response = await apiFetch(`/api/local/projects/${encodeURIComponent(project.id)}/availability`,
                                        { cache: 'no-store', signal: controller.signal })
        if (epoch !== resumeEpoch || sessionReloading || localProject.value !== project) throw new Error('Workspace changed')
        if (response.status === 404) {
          forgetDeletedProject(project.id, inputVersion, editVersion, true, uploadedId.value)
          projects.value = projects.value.filter(item => item.id !== project.id)
          deleteTarget.value = null
          deletionMessage.value = '当前项目已到期或不可访问，页面内容已清除；未保存的修改无法恢复。'
          void loadDeletions()
          void loadProjects()
        } else if (!response.ok) throw new Error('Project verification failed')
      } finally { window.clearTimeout(timeout) }
    }
    if (epoch !== resumeEpoch || sessionReloading) return
    document.documentElement.removeAttribute('data-cutflow-resume')
    await nextTick()
    if (epoch === resumeEpoch) (document.querySelector<HTMLElement>('.caption-row input:not(:disabled)') || document.getElementById('topic'))?.focus()
  } catch {
    if (epoch === resumeEpoch && !sessionReloading) {
      resumeMessage.value = '无法确认页面状态，请检查本地服务后重试。'
      resumeChecking.value = false
      await nextTick()
      if (epoch === resumeEpoch) resumeRetryButton.value?.focus()
    }
  } finally {
    if (epoch === resumeEpoch) resumeChecking.value = false
  }
}

function onPageShow(event: PageTransitionEvent) {
  if (!event.persisted) return
  document.documentElement.setAttribute('data-cutflow-resume', '')
  void resumeCachedWorkspace()
}

function reloadForSessionChange(keepRecoveryAccount?: string) {
  sessionReloading = true
  clearProjectRequestRecovery(keepRecoveryAccount)
  clearRecentSessionReferences()
  try { localStorage.setItem(sessionChangeKey, crypto.randomUUID()) } catch { /* BroadcastChannel is an alternate signal. */ }
  try { sessionChannel?.postMessage('changed') } catch { /* Storage event is an alternate signal. */ }
  window.removeEventListener('beforeunload', warnBeforeUnload)
  window.location.reload()
}

async function submitInvitation() {
  if (authBusy.value || !invitation.value.trim()) { authMessage.value = '请输入邀请码。'; return }
  authBusy.value = true
  authMessage.value = ''
  try {
    const response = await fetch('/api/local/session', { method: 'POST', credentials: 'same-origin',
      headers: { 'Content-Type': 'application/json', 'X-Cutflow-Login': '1' }, body: JSON.stringify({ invitation: invitation.value.trim() }) })
    if (response.status === 429) throw new Error('登录尝试过多，请稍后再试。')
    if (!response.ok) throw new Error('邀请码无效、已使用或已过期。')
    const result = await response.json().catch(() => null)
    const account = typeof result?.accountId === 'string' && /^[a-f0-9]{32}$/.test(result.accountId) ? result.accountId : undefined
    invitation.value = ''
    reloadForSessionChange(account)
  } catch (e) {
    authMessage.value = e instanceof TypeError ? '无法连接本地服务。' : (e as Error).message
  } finally { authBusy.value = false }
}

async function logout() {
  if (authBusy.value || !window.confirm('退出登录会清除本页面及其他标签页未保存的内容，已保存项目可以重新读取。继续吗？')) return
  authBusy.value = true
  authMessage.value = ''
  try {
    const response = await apiFetch('/api/local/session', { method: 'DELETE' })
    if (!response.ok && response.status !== 401) throw new Error('退出失败，会话仍可能有效，请重试。')
    reloadForSessionChange()
  } catch {
    authMessage.value = '退出失败，会话仍可能有效，请检查本地服务后重试。'
  } finally { authBusy.value = false }
}

function rememberProject(id: string) {
  try {
    localStorage.setItem(recentProjectKey, id)
    localStorage.setItem(recentActivityKey, JSON.stringify({ type: 'project', id }))
  } catch { /* Storage may be disabled. */ }
  syncDeepLink(id)
}

function rememberAnalysis(id: string) {
  try {
    localStorage.setItem(recentAnalysisKey, id)
    localStorage.setItem(recentActivityKey, JSON.stringify({ type: 'analysis', id }))
  } catch { /* Manual recovery remains available. */ }
  syncDeepLink(undefined, id)
}

function rememberUnsavedInput() {
  const hasInput = !!(topic.value || keyword.value || duration.value !== 45 || transcript.value || selectedFile.value)
  try { localStorage.setItem(recentActivityKey, JSON.stringify({ type: hasInput ? 'draft' : 'empty' })) } catch { /* Storage may be disabled. */ }
}

function hasUnsavedIntent() {
  return !!localProject.value && editingIntent.value &&
    (intentTopic.value !== topic.value || intentKeyword.value !== keyword.value || intentDuration.value !== duration.value)
}

function warnBeforeUnload(event: BeforeUnloadEvent) {
  const unsaved = localProject.value
    ? (!!firstId.value && (!localProject.value.hasCurrentRevision || savedEditVersion !== editVersion || selectedRange.value.outsideEdits > 0))
    : !!(topic.value || keyword.value || duration.value !== 45 || transcript.value || selectedFile.value)
  if (unsaved || hasUnsavedIntent() || uploadBusy.value || !!pendingCreate || !!pendingSave || !!pendingRestore || !!pendingIntent ||
      !!pendingAnalysis || !!pendingPreview || !!pendingExport || pendingRetries.size > 0 || projectRequestRecovery.value.length > 0) {
    event.preventDefault()
    event.returnValue = ''
  }
}

async function startWorkspace() {
  await Promise.all([loadProjects(), loadDeletions(), loadCapabilities()])
  const deepLink = readDeepLink()
  let projectId: string | null = null
  let analysisId: string | null = null
  let stored: string | null = null
  try {
    projectId = localStorage.getItem(recentProjectKey)
    analysisId = localStorage.getItem(recentAnalysisKey)
    stored = localStorage.getItem(recentActivityKey)
  } catch { /* Explicit links still work when browser storage is unavailable. */ }
  try {
    let activity: { type?: string; id?: string } | null = null
    try { activity = stored ? JSON.parse(stored) : null } catch { /* Fall back to older stored keys. */ }
    if (deepLink.projectId) {
      restoreId.value = deepLink.projectId; void restoreProject()
    } else if (deepLink.analysisId) {
      restoreJobId.value = deepLink.analysisId; restoreAnalysis()
    } else if (activity?.type === 'draft') {
      restoreMessage.value = '上次输入尚未保存，刷新后无法恢复；可从项目列表或任务编号继续。'
    } else if (activity?.type === 'empty') {
      // An intentionally cleared workspace should not reopen older content.
    } else if (activity?.type === 'analysis' && typeof activity.id === 'string' && /^[a-f0-9]{32}$/.test(activity.id)) {
      restoreJobId.value = activity.id; restoreAnalysis()
    } else if (activity?.type === 'project' && typeof activity.id === 'string' && /^[a-f0-9]{32}$/.test(activity.id)) {
      restoreId.value = activity.id; void restoreProject()
    } else if (projectId && /^[a-f0-9]{32}$/.test(projectId)) {
      restoreId.value = projectId; void restoreProject()
    } else if (analysisId && /^[a-f0-9]{32}$/.test(analysisId)) {
      restoreJobId.value = analysisId; restoreAnalysis()
    }
    if (!restoreJobId.value && analysisId && /^[a-f0-9]{32}$/.test(analysisId)) restoreJobId.value = analysisId
  } catch { /* Manual project recovery remains available. */ }
}

onMounted(async () => {
  window.addEventListener('beforeunload', warnBeforeUnload)
  window.addEventListener('storage', onSessionStorageChange)
  window.addEventListener('pagehide', onPageHide)
  window.addEventListener('pageshow', onPageShow)
  document.addEventListener('visibilitychange', onSessionVisibilityChange)
  window.visualViewport?.addEventListener('resize', keepCaptionVisible)
  try {
    sessionChannel = new BroadcastChannel('cutflow.session')
    sessionChannel.onmessage = () => reloadAfterExternalSessionChange()
  } catch { /* Storage event is an alternate signal. */ }
  projectCheckTimer = window.setInterval(() => {
    if (document.visibilityState === 'visible' && !document.documentElement.hasAttribute('data-cutflow-resume')) void verifyCurrentProject()
  }, 30000)
  await initializeSession()
})

async function loadCapabilities() {
  try {
    const response = await apiFetch('/api/local/capabilities')
    if (response.ok) rerankConfigured.value = (await response.json()).rerankConfigured === true
  } catch { /* Rules remain available when capability discovery fails. */ }
}

function rankingLabel(ranking: Ranking | undefined) {
  if (ranking?.mode === 'model') return '本次使用本机模型服务重排；切点和原文依据仍由规则校验。'
  if (ranking?.mode === 'rules_fallback') return '模型未返回有效排序，已回退到规则结果。'
  return '本次使用规则排序。'
}

function repeatedTranscriptWarning(warnings: unknown) {
  return Array.isArray(warnings) && warnings.includes('repeated_transcript')
    ? '转写中检测到大量重复内容，可能存在识别错误；请回听原声并核对原文。' : ''
}

function validAnalysisResult(result: unknown): result is { transcript: { sentences: Sentence[] }; candidates: Candidate[]; diagnostics?: Diagnostics | null; ranking?: Ranking; warnings?: string[] } {
  if (!result || typeof result !== 'object') return false
  const value = result as { transcript?: { sentences?: unknown }; candidates?: unknown; warnings?: unknown }
  if (!value.transcript || !Array.isArray(value.transcript.sentences) || !value.transcript.sentences.length) return false
  if (!Array.isArray(value.candidates)) return false
  if (value.warnings !== undefined && !Array.isArray(value.warnings)) return false
  return value.transcript.sentences.every(sentence =>
    sentence && typeof sentence.id === 'string' && sentence.id.length > 0 &&
    Number.isInteger(sentence.startMs) && sentence.startMs >= 0 &&
    Number.isInteger(sentence.endMs) && sentence.endMs > sentence.startMs &&
    typeof sentence.text === 'string' && sentence.text.length > 0)
}

watch(useLocalModel, () => {
  inputVersion++
  searchStatus.value = ''
  candidates.value = null
  diagnostics.value = null
  rankingMessage.value = ''
})

async function loadProjects(append = false) {
  if (projectsLoading.value) return
  projectsLoading.value = true
  projectsMessage.value = ''
  try {
    const offset = append ? projects.value.length : 0
    const response = await apiFetch(`/api/local/projects?limit=20&offset=${offset}`)
    if (!response.ok) throw new Error('无法读取项目列表，请检查本地数据库配置。')
    const result = await response.json()
    projects.value = append ? [...projects.value, ...result.projects] : result.projects
    projectsMore.value = result.hasMore
  } catch {
    projectsMessage.value = '无法读取项目列表，请检查本地服务和数据库配置。'
  } finally { projectsLoading.value = false }
}

function uncertainRequestWarning() {
  const requests = [
    pendingCreate && '创建项目', pendingSave && '保存片段', pendingRestore && '还原版本', pendingIntent && '更新目标',
    pendingAnalysis && '提交分析', pendingPreview && '生成样片', pendingExport && '导出', pendingRetries.size && '重试任务'
  ].filter(Boolean)
  return requests.length
    ? `\n\n以下请求的结果尚未确认：${requests.join('、')}。切换后无法在此页面使用原请求安全重试；它们可能已在服务端成功。建议先取消切换并重试原请求。`
    : ''
}

function discardPendingRequests() {
  pendingCreate = null; pendingSave = null; pendingRestore = null; pendingIntent = null
  pendingAnalysis = null; pendingPreview = null; pendingExport = null; pendingRetries.clear()
}

function openProject(id: string) {
  if (saving.value || uploadBusy.value || analysisBusy.value || deleteBusy.value || previewBusy.value || exportBusy.value || previewCancelBusy.value || exportCancelBusy.value || !id.trim()) return
  const hasContent = !!(topic.value || keyword.value || duration.value !== 45 || transcript.value || selectedFile.value || uploadedId.value || localProject.value)
  const warning = uncertainRequestWarning()
  if ((hasContent || warning) && !window.confirm(`读取项目会替换当前页面内容，未保存的修改将丢失。${warning}\n\n继续吗？`)) return
  restoreId.value = id.trim()
  void restoreProject(true)
}

async function loadDeletions() {
  if (deletionsLoading.value) return
  deletionsLoading.value = true
  try {
    const response = await apiFetch('/api/local/deletions?limit=20')
    if (!response.ok) throw new Error('无法读取清理状态。')
    const result = await response.json()
    deletions.value = result.deletions
    deletionsMore.value = result.hasMore
  } catch {
    deletionMessage.value = '无法读取清理状态，请检查本地服务。'
  } finally { deletionsLoading.value = false }
}

function forgetDeletedProject(id: string, inputSnapshot: number, editSnapshot: number, wasCurrent: boolean, sourceAtStart: string) {
  forgetProjectRequestsForProject(id)
  if (localProject.value?.id === id) {
    const unchanged = inputSnapshot === inputVersion && editSnapshot === editVersion
    localProject.value = null
    previewGeneration++; exportGeneration++; analysisGeneration++
    window.clearTimeout(previewTimer); window.clearTimeout(exportTimer); window.clearTimeout(analysisTimer)
    previewJob.value = ''; previewReady.value = false; previewState.value = ''; pendingPreview = null
    exportJob.value = ''; exportReady.value = false; exportState.value = ''; pendingExport = null
    uploadedId.value = ''; recoveredAnalysis.value = null
    pendingSave = null; pendingRestore = null; pendingIntent = null; pendingAnalysis = null
    if (unchanged) {
      topic.value = ''; keyword.value = ''; duration.value = 45; transcript.value = ''
      submittedSentences.value = []; candidates.value = null; diagnostics.value = null
      firstId.value = ''; lastId.value = ''; captionEdits.value = {}
      analysisJob.value = ''; analysisState.value = ''; restoreJobId.value = ''; analysisWarning.value = ''
      selectedFile.value = null
      if (videoFileInput.value) videoFileInput.value.value = ''
      if (mediaUrl.value) URL.revokeObjectURL(mediaUrl.value)
      mediaUrl.value = ''
    } else {
      saveMessage.value = '项目已进入清理；页面中后来修改的内容未保存。'
    }
    rememberUnsavedInput()
  } else if (wasCurrent && !localProject.value && inputSnapshot !== inputVersion) {
    if (uploadedId.value === sourceAtStart) uploadedId.value = ''
    saveMessage.value = '项目已进入清理；页面中后来修改的内容未保存。'
    rememberUnsavedInput()
  }
  if (restoreId.value.trim() === id) { restoreId.value = ''; restoreMessage.value = '' }
  try {
    if (localStorage.getItem(recentProjectKey) === id) localStorage.removeItem(recentProjectKey)
    const stored = localStorage.getItem(recentActivityKey)
    const activity = stored ? JSON.parse(stored) : null
    if (activity?.type === 'project' && activity.id === id) rememberUnsavedInput()
  } catch { /* Storage may be disabled or contain invalid data. */ }
  const currentDeepLink = readDeepLink()
  if (currentDeepLink.projectId === id) syncDeepLink(undefined, currentDeepLink.analysisId)
}

async function verifyCurrentProject() {
  if (document.documentElement.hasAttribute('data-cutflow-resume')) return
  const project = localProject.value
  if (!project || projectCheckBusy || sessionReloading || !sessionReady.value) return
  projectCheckBusy = true
  const controller = new AbortController()
  const timeout = window.setTimeout(() => controller.abort(), 10000)
  try {
    const response = await apiFetch(`/api/local/projects/${encodeURIComponent(project.id)}/availability`,
                                    { cache: 'no-store', signal: controller.signal })
    if (response.status !== 404 || localProject.value !== project || sessionReloading) return
    forgetDeletedProject(project.id, inputVersion, editVersion, true, uploadedId.value)
    projects.value = projects.value.filter(item => item.id !== project.id)
    deleteTarget.value = null
    deletionMessage.value = '当前项目已到期或不可访问，页面内容已清除；未保存的修改无法恢复。'
    void loadDeletions()
    void loadProjects()
  } catch { /* A network error does not prove that the project was deleted. */ }
  finally { window.clearTimeout(timeout); projectCheckBusy = false }
}

async function confirmDeletion() {
  const target = deleteTarget.value
  if (!target || deleteBusy.value || saving.value || uploadBusy.value || analysisBusy.value) return
  const inputSnapshot = inputVersion
  const editSnapshot = editVersion
  const wasCurrent = localProject.value?.id === target.id
  const sourceAtStart = uploadedId.value
  deleteBusy.value = true
  deletionMessage.value = ''
  try {
    const response = await apiFetch(`/api/local/projects/${encodeURIComponent(target.id)}`, {
      method: 'DELETE', headers: { 'X-Cutflow-Confirm': 'delete' }
    })
    if (!response.ok) throw new Error(response.status === 503 ? '清理存储未配置，请检查本地服务。' : '无法提交清理请求。')
    forgetDeletedProject(target.id, inputSnapshot, editSnapshot, wasCurrent, sourceAtStart)
    projects.value = projects.value.filter(project => project.id !== target.id)
    deleteTarget.value = null
    deletionMessage.value = '已撤销项目访问并提交清理；请保持执行器运行。'
    await loadDeletions()
    void loadProjects()
  } catch (e) {
    deletionMessage.value = e instanceof TypeError ? '请求结果未知，可再次确认提交并刷新清理状态。' : (e as Error).message
  } finally { deleteBusy.value = false }
}

function updatedLabel(updatedAt: number | null) {
  return updatedAt ? new Date(updatedAt * 1000).toLocaleString() : '更新时间未知'
}

function expiryLabel(expiresAt: number | null) {
  return expiresAt ? `到期：${new Date(expiresAt * 1000).toLocaleString()}` : '旧项目未启用自动到期'
}

function eastAsianWidthUnits(text: string): number {
  let units = 0
  for (const ch of Array.from(text)) {
    const code = ch.codePointAt(0) || 0
    const wide = (code >= 0x1100 && code <= 0x115f) || (code >= 0x2e80 && code <= 0xa4cf) ||
      (code >= 0xac00 && code <= 0xd7a3) || (code >= 0xf900 && code <= 0xfaff) ||
      (code >= 0xfe30 && code <= 0xfe4f) || (code >= 0xff00 && code <= 0xff60) ||
      (code >= 0xffe0 && code <= 0xffe6) || (code >= 0x1f300 && code <= 0x1faff) || (code >= 0x20000 && code <= 0x3fffd)
    units += wide || ch === 'M' || ch === 'm' || ch === 'W' || ch === 'w' ? 2 : 1
  }
  return units
}

async function loadSavedExportDocument() {
  const project = localProject.value
  const serial = ++savedExportDocSerial
  savedExportDoc.value = null
  savedExportDocError.value = ''
  savedExportDocLoading.value = false
  if (!project || !project.hasCurrentRevision || project.revision <= 0) return
  const projectId = project.id
  const revision = project.revision
  savedExportDocLoading.value = true
  try {
    const response = await apiFetch(
      `/api/local/projects/${encodeURIComponent(projectId)}/revisions/${revision}`, { cache: 'no-store' })
    if (!response.ok) throw new Error('read failed')
    const raw = await response.json()
    if (serial !== savedExportDocSerial || localProject.value?.id !== projectId || localProject.value?.revision !== revision) return
    savedExportDoc.value = parseRevisionDocument(raw, revision)
  } catch {
    if (serial === savedExportDocSerial) savedExportDocError.value = '无法读取当前已保存版本的字幕预览，请检查本地服务后重试。'
  } finally {
    if (serial === savedExportDocSerial) savedExportDocLoading.value = false
  }
}
watch(() => [localProject.value?.id, localProject.value?.revision, localProject.value?.hasCurrentRevision],
      () => { void loadSavedExportDocument() }, { immediate: true })

const exportPreviewRows = computed<SavedSubtitleRow[]>(() => {
  const doc = savedExportDoc.value
  if (!doc) return []
  return doc.captions.map((caption, index) => {
    const chars = Array.from(caption.text).length
    const units = eastAsianWidthUnits(caption.text)
    const perLine = units > 48 ? 18 : 12
    const estimatedLines = units === 0 ? 0 : Math.max(1, Math.ceil(units / perLine))
    const durationMs = caption.endMs - caption.startMs
    const warnings: string[] = []
    let invalid = false
    if (!caption.text.trim() || Array.from(caption.text).length > 100 || /[\x00\r\n]/.test(caption.text) ||
        durationMs <= 0 || durationMs < 10 || caption.endMs > doc.durationMs) {
      invalid = true
      warnings.push('格式不符合渲染要求（空白、换行、超 100 字或时间越界）')
    }
    if (durationMs < 800) warnings.push(`阅读时长偏短（${secondsText(durationMs)} 秒 < 0.8 秒）`)
    if (units > 48 || chars > 28) {
      warnings.push(`长字幕：${chars} 字 / 估算宽 ${units} 单位，预计缩字并排约 ${estimatedLines} 行`)
    } else if (estimatedLines >= 3) {
      warnings.push(`换行较密（估算约 ${estimatedLines} 行）`)
    }
    return { index: index + 1, id: caption.id, startMs: caption.startMs, endMs: caption.endMs, durationMs,
             chars, units, estimatedLines, shrinksFont: units > 48, text: caption.text, warnings, invalid }
  })
})

const exportPreviewSummary = computed(() => {
  const rows = exportPreviewRows.value
  const warnRows = rows.filter(row => row.warnings.length && !row.invalid)
  const invalidRows = rows.filter(row => row.invalid)
  return { total: rows.length, warnings: warnRows.length, invalid: invalidRows.length }
})

const exportPreviewBlocking = computed(() => {
  if (!localProject.value?.hasCurrentRevision) return false
  if (savedExportDocLoading.value) return '正在读取导出字幕预览，请稍候。'
  if (savedExportDocError.value || !savedExportDoc.value || savedExportDoc.value.revision !== localProject.value.revision) {
    return '请先确认导出字幕预览已成功加载。'
  }
  if (exportPreviewSummary.value.invalid > 0) return `有 ${exportPreviewSummary.value.invalid} 行字幕不符合渲染要求，请先修改并重新保存。`
  if (!previewReady.value) return ''
  return ''
})

function exportConfirmation(revision: number, expiresAt: number | null | undefined, retry = false) {
  const duration = selectedRange.value.durationMs
  const durationText = duration === undefined ? '时长未知，请重新读取项目' : `时长 ${secondsText(duration)} 秒`
  const expiry = expiresAt === undefined ? '到期时间请在项目列表查看' : expiryLabel(expiresAt)
  const summary = exportPreviewSummary.value
  const previewLine = summary.total
    ? `硬字幕预览：共 ${summary.total} 行${summary.warnings ? `，${summary.warnings} 行有换行/时长预警` : '，无长字幕或时长预警'}。`
    : ''
  return `确认${retry ? '重试' : ''}导出第 ${revision} 版？\n${durationText} · 1080×1920\n${expiry}\n${previewLine}成片使用当前已保存样片对应的字幕内容。`
}

async function restoreProject(discardPending = false) {
  if (!restoreId.value.trim() || saving.value || uploadBusy.value || analysisBusy.value) return
  saving.value = true
  restoreMessage.value = ''
  const snapshot = inputVersion
  const editSnapshot = editVersion
  const analysisSnapshot = analysisGeneration
  const requestedId = restoreId.value.trim()
  try {
    const response = await apiFetch(`/api/local/projects/${encodeURIComponent(requestedId)}`)
    if (!response.ok) {
      if (response.status === 404) {
        const current = readDeepLink()
        if (current.projectId === requestedId) syncDeepLink(undefined, current.analysisId)
      }
      throw new Error(response.status === 404 ? '找不到该本地项目。' : '无法读取本地项目，请检查数据库配置。')
    }
    const project = await response.json()
    if (snapshot !== inputVersion || editSnapshot !== editVersion || analysisSnapshot !== analysisGeneration ||
        requestedId !== restoreId.value.trim() || uploadBusy.value || analysisBusy.value) {
      restoreMessage.value = '页面内容已更改，请再次读取项目。'
      return
    }
    if (project.cues.length !== project.sentences.length || project.cues.some((c: Sentence, i: number) =>
      c.id !== project.sentences[i].id || c.startMs !== project.sentences[i].startMs || c.endMs !== project.sentences[i].endMs || c.text !== project.sentences[i].text)) {
      throw new Error('该项目的字幕结构暂不支持在此页面恢复。')
    }
    if (discardPending) discardPendingRequests()
    analysisGeneration++
    window.clearTimeout(analysisTimer)
    recoveredAnalysis.value = null
    analysisWarning.value = ''
    if (analysisJob.value) {
      recoveringJob = true
      analysisState.value = '已切换项目，分析任务未取消；如需查看请重新读取任务。'
    }
    topic.value = project.topic
    duration.value = project.targetSec
    keyword.value = project.requiredKeyword
    transcript.value = project.sentences.map((s: Sentence) => `${s.startMs / 1000}-${s.endMs / 1000} ${s.text}`).join('\n')
    submittedSentences.value = project.sentences
    candidates.value = project.hasCurrentRevision ? [] : null
    diagnostics.value = null
    const edit = project.latestRevision?.edit
    firstId.value = edit?.source.firstSentenceId ?? project.sentences[0].id
    lastId.value = edit?.source.lastSentenceId ?? project.sentences[project.sentences.length - 1].id
    layout.value = edit?.layout ?? 'contain'
    captionStyle.value = edit?.style ?? 'standard'
    highlightInput.value = (edit?.highlightWords ?? []).join('，')
    captionEdits.value = Object.fromEntries(project.sentences.map((s: Sentence) => [s.id, s.text]))
    for (const override of edit?.captionOverrides ?? []) captionEdits.value[override.cueId] = override.text
    previewGeneration++
    window.clearTimeout(previewTimer)
    previewJob.value = ''
    previewReady.value = false
    previewState.value = ''
    pendingPreview = null
    exportGeneration++
    window.clearTimeout(exportTimer)
    exportJob.value = ''
    exportReady.value = false
    exportState.value = ''
    pendingExport = null
    localProject.value = { id: project.id, intentId: project.intentId, revision: project.revision,
      hasCurrentRevision: project.hasCurrentRevision, expiresAt: project.expiresAt }
    baselineEdit.value = null
    if (project.hasCurrentRevision && project.latestRevision?.revision === project.revision) {
      baselineFromEdit(project.id, project.revision, project.latestRevision.edit)
    }
    editingIntent.value = false
    selectedFile.value = null
    if (videoFileInput.value) videoFileInput.value.value = ''
    if (mediaUrl.value) URL.revokeObjectURL(mediaUrl.value)
    mediaUrl.value = ''
    uploadedId.value = project.uploadId || ''
    savedEditVersion = project.hasCurrentRevision ? editVersion : -1
    rememberProject(project.id)
    saveMessage.value = project.hasCurrentRevision ? `已恢复第 ${project.revision} 版。转写和字幕使用本地数据库内容。` :
      '当前目标尚无保存版本，请查找候选或调整片段后保存。'
    restoreMessage.value = project.topic ? '项目已恢复。' : '项目已恢复。该项目没有保存主题，重新查找候选前请填写。'
    if (project.hasCurrentRevision) void restoreProjectJobs(project.id, project.intentId, project.revision, editVersion)
  } catch (e) {
    restoreMessage.value = e instanceof TypeError ? '无法连接本地服务。' : (e as Error).message
  } finally { saving.value = false }
}

async function restoreProjectJobs(id: string, intentId: string, revision: number, editSnapshot: number) {
  try {
    const response = await apiFetch(`/api/local/projects/${encodeURIComponent(id)}/jobs`)
    if (!response.ok) return
    const result = await response.json()
    if (localProject.value?.id !== id || localProject.value.intentId !== intentId ||
        localProject.value.revision !== revision || result.intentId !== intentId || result.revision !== revision ||
        editSnapshot !== editVersion) return
    if (result.jobs.preview && !previewJob.value) {
      previewJob.value = result.jobs.preview
      void pollPreview(previewJob.value, ++previewGeneration, revision)
    }
    if (result.jobs.export && !exportJob.value) {
      exportJob.value = result.jobs.export
      exportRevision.value = revision
      void pollExport(exportJob.value, ++exportGeneration, revision)
    }
  } catch { /* The saved project can still be edited if task lookup is unavailable. */ }
}

function clearHistoryComparison() {
  compareRequestGeneration++
  compareDocs.value = {}
  compareLoading.value = false
  compareMessage.value = ''
  compareBase.value = 0
  compareTarget.value = 0
  historySrtMessage.value = ''
  historySrtError.value = false
}

watch(() => [localProject.value?.id, localProject.value?.intentId, localProject.value?.revision], (next, previous) => {
  historyGeneration++
  history.value = []
  historyMore.value = false
  historyLoading.value = false
  selectedHistory.value = 0
  historyMessage.value = ''
  if (!previous || next[0] !== previous[0] || next[1] !== previous[1]) {
    clearHistoryComparison()
    compareTarget.value = localProject.value?.revision || 0
  } else if (next[2] !== previous[2]) {
    compareBase.value = Number(previous[2]) || 0
    compareTarget.value = Number(next[2]) || 0
  }
  if (localProject.value && localProject.value.revision > 0) void loadHistory()
  if (localProject.value) void verifyCurrentProject()
})
watch(selectedHistory, (value, old) => {
  if (value && value !== old && localProject.value) {
    compareBase.value = value
    compareTarget.value = localProject.value.revision
    void loadComparisonDocuments()
  }
})
watch([compareBase, compareTarget], () => { void loadComparisonDocuments() })

function parseRevisionDocument(raw: any, expectedRevision: number, summary?: RevisionSummary): RevisionDocument {
  const edit = raw?.edit
  const source = edit?.source
  const captions = Array.isArray(edit?.captions) ? edit.captions : null
  if (!raw || raw.revision !== expectedRevision || typeof raw.intentId !== 'string' ||
      !source || typeof source.inMs !== 'number' || typeof source.outMs !== 'number' || source.outMs <= source.inMs ||
      !Array.isArray(captions) ||
      captions.some((c: any) => !c || typeof c.id !== 'string' || typeof c.startMs !== 'number' ||
                                typeof c.endMs !== 'number' || c.endMs <= c.startMs || typeof c.text !== 'string') ||
      !['contain', 'cover'].includes(edit.layout) ||
      !['standard', 'bold', 'minimal'].includes(edit.style || 'standard') ||
      (edit.highlightWords !== undefined && (!Array.isArray(edit.highlightWords) || edit.highlightWords.some((w: any) => typeof w !== 'string')))) {
    throw new Error('Invalid revision document')
  }
  const intentId = raw.intentId
  const restorable = summary ? summary.restorable : intentId === localProject.value?.intentId
  return {
    revision: expectedRevision, intentId, restorable,
    restoredFromRevision: typeof raw.restoredFromRevision === 'number' ? raw.restoredFromRevision : null,
    sourceFirst: String(source.firstSentenceId || ''), sourceLast: String(source.lastSentenceId || ''),
    inMs: source.inMs, outMs: source.outMs, durationMs: source.outMs - source.inMs,
    layout: edit.layout, style: edit.style || 'standard',
    highlightWords: (edit.highlightWords || []).filter((w: string) => w.trim()),
    captions: captions.map((c: RevisionCaption) => ({ id: c.id, startMs: c.startMs, endMs: c.endMs, text: c.text })),
  }
}

const DRAFT_REVISION_ID = -1
function draftRevisionDocument(): RevisionDocument | null {
  const project = localProject.value
  const range = selectedRange.value
  if (!project || !firstId.value || range.startMs === undefined || range.endMs === undefined) return null
  const startMs = range.startMs
  const endMs = range.endMs
  const captions: RevisionCaption[] = []
  for (const sentence of submittedSentences.value) {
    if (sentence.endMs <= startMs || sentence.startMs >= endMs) continue
    captions.push({
      id: sentence.id,
      startMs: Math.max(startMs, sentence.startMs) - startMs,
      endMs: Math.min(endMs, sentence.endMs) - startMs,
      text: captionEdits.value[sentence.id] ?? sentence.text,
    })
  }
  return {
    revision: DRAFT_REVISION_ID, intentId: project.intentId, restorable: false, restoredFromRevision: null,
    sourceFirst: firstId.value, sourceLast: lastId.value,
    inMs: startMs, outMs: endMs, durationMs: endMs - startMs,
    layout: layout.value, style: captionStyle.value, highlightWords: parsedHighlightWords(), captions,
  }
}

function revisionSideLabel(doc: RevisionDocument, prefix: string): string {
  return doc.revision === DRAFT_REVISION_ID ? `${prefix}草稿` : `${prefix} ${doc.revision} 版`
}
function comparisonCardTitle(doc: RevisionDocument): string {
  return doc.revision === DRAFT_REVISION_ID ? '当前未保存草稿' : `第 ${doc.revision} 版`
}

async function loadComparisonDocuments() {
  const project = localProject.value
  compareRequestGeneration++
  const generation = compareRequestGeneration
  compareMessage.value = ''
  if (!project || !compareBase.value || !compareTarget.value) return
  const revisions = Array.from(new Set([compareBase.value, compareTarget.value]))
    .filter(value => value !== DRAFT_REVISION_ID)
    .sort((a, b) => a - b)
  const missing = revisions.filter(value => {
    const cached = compareDocs.value[String(value)]
    return !cached || cached.intentId !== project.intentId || value === project.revision
  })
  const needsSavedBaseline = compareBase.value === DRAFT_REVISION_ID || compareTarget.value === DRAFT_REVISION_ID
  if (needsSavedBaseline && project.revision > 0 && project.hasCurrentRevision && !revisions.includes(project.revision)) {
    missing.push(project.revision)
  }
  compareLoading.value = missing.length > 0
  try {
    const docs: Record<string, RevisionDocument> = {}
    for (const revision of missing) {
      const summary = history.value.find(item => item.revision === revision)
      const response = await apiFetch(
        `/api/local/projects/${encodeURIComponent(project.id)}/revisions/${revision}`, { cache: 'no-store' })
      if (!response.ok) throw new Error(`无法读取第 ${revision} 版。`)
      const raw = await response.json()
      if (generation !== compareRequestGeneration || localProject.value?.id !== project.id) return
      docs[revision] = parseRevisionDocument(raw, revision, summary)
    }
    if (generation !== compareRequestGeneration) return
    compareDocs.value = { ...compareDocs.value, ...docs }
  } catch (e) {
    if (generation === compareRequestGeneration) {
      compareMessage.value = e instanceof Error && e.message.startsWith('无法读取')
        ? e.message + '请检查版本是否存在或已被清理后重试。'
        : '版本内容读取或校验失败，请刷新版本历史后重试。'
    }
  } finally {
    if (generation === compareRequestGeneration) compareLoading.value = false
  }
}

const draftStatus = computed(() => {
  const project = localProject.value
  if (!project) return { dirty: false, lines: [] as string[] }
  const lines: string[] = []
  const sentences = submittedSentences.value
  const editedIds = sentences.filter(s => (captionEdits.value[s.id] ?? s.text) !== s.text).map(s => s.id)
  const outsideCount = selectedRange.value.outsideEdits || 0
  if (outsideCount) lines.push(`${outsideCount} 条选段范围外的修改不会包含在本次保存中（对应句子 ${editedIds.filter(id => !comparisonDraftInRange(id)).join('、') || '见编辑器'}）`)
  if (project.hasCurrentRevision && compareDocs.value[String(project.revision)]) {
    const saved = compareDocs.value[String(project.revision)]!
    const savedMap = new Map(saved.captions.map(c => [c.id, c]))
    const draft = draftRevisionDocument()
    if (draft) {
      const changedText = draft.captions.filter(c => savedMap.has(c.id) && savedMap.get(c.id)!.text !== c.text)
      const addedInRange = draft.captions.filter(c => !savedMap.has(c.id))
      const removedInRange = saved.captions.filter(c => !draft.captions.some(d => d.id === c.id))
      if (changedText.length) lines.push(`未保存的字幕文本改动：${changedText.length} 句（${changedText.map(c => c.id).join('、')}）`)
      if (addedInRange.length) lines.push(`未保存的新纳入字幕：${addedInRange.map(c => c.id).join('、')}`)
      if (removedInRange.length) lines.push(`未保存的范围移出字幕：${removedInRange.map(c => c.id).join('、')}`)
    }
  } else {
    const modifiedCount = editedIds.length - outsideCount
    if (modifiedCount > 0) lines.push(`当前有 ${modifiedCount} 句范围内字幕与原文不同且尚未保存`)
  }
  const savedEditChanged = hasUnsavedEditChanges.value
  if (savedEditChanged && !lines.length) lines.push('当前编辑器状态与已保存版本不同（首尾范围、样式或高亮设置），尚未保存')
  if (hasUnsavedIntent()) lines.push('另有未提交的项目目标修改（不影响本对比，提交后需重新选段保存）')
  return { dirty: lines.length > 0, lines }
})

function comparisonDraftInRange(id: string): boolean {
  return draftRevisionDocument()?.captions.some(c => c.id === id) || false
}

function compareSideDocument(value: number): RevisionDocument | undefined {
  return value === DRAFT_REVISION_ID ? draftRevisionDocument() || undefined : compareDocs.value[String(value)]
}

const comparison = computed(() => {
  if (!compareBase.value || !compareTarget.value) return null
  const base = compareSideDocument(compareBase.value)
  const target = compareSideDocument(compareTarget.value)
  if (!base || !target) return null
  const metaChanges: string[] = []
  if (base.inMs !== target.inMs || base.outMs !== target.outMs) {
    const deltaSec = (target.durationMs - base.durationMs) / 1000
    const delta = deltaSec === 0 ? '' : `（${deltaSec > 0 ? '+' : ''}${secondsText(deltaSec)} 秒）`
    metaChanges.push(`片段范围：${clock(base.inMs)}—${clock(base.outMs)} → ${clock(target.inMs)}—${clock(target.outMs)}，时长 ${secondsText(base.durationMs)} 秒 → ${secondsText(target.durationMs)} 秒${delta}`)
  }
  if (base.layout !== target.layout) {
    metaChanges.push(`画面构图：${layoutLabels[base.layout] || base.layout} → ${layoutLabels[target.layout] || target.layout}`)
  }
  if (base.style !== target.style) {
    metaChanges.push(`字幕样式：${captionStyleLabels[base.style] || base.style} → ${captionStyleLabels[target.style] || target.style}`)
  }
  const wordsBefore = base.highlightWords.join('，') || '无'
  const wordsAfter = target.highlightWords.join('，') || '无'
  if (wordsBefore !== wordsAfter) metaChanges.push(`关键词高亮：${wordsBefore} → ${wordsAfter}`)

  const targetById = new Map(target.captions.map(c => [c.id, c]))
  const usedTarget = new Set<string>()
  const rows: CaptionDiffRow[] = []
  for (const left of base.captions) {
    const right = targetById.get(left.id)
    if (right) usedTarget.add(right.id)
    if (!right) {
      rows.push({ key: `removed-${left.id}`, state: 'removed', label: '仅基准版本有', before: left, after: null })
    } else if (right.text !== left.text) {
      const delta = Array.from(right.text).length - Array.from(left.text).length
      const deltaText = delta !== 0 ? `（字数 ${delta > 0 ? '+' : ''}${delta}）` : ''
      rows.push({ key: `changed-${left.id}`, state: 'changed', label: `文本修改${deltaText}`, before: left, after: right })
    } else if (right.startMs !== left.startMs || right.endMs !== left.endMs) {
      rows.push({ key: `shift-${left.id}`, state: 'same', label: '文本相同（片内起止秒随选段范围变化）', before: left, after: right })
    } else {
      rows.push({ key: `same-${left.id}`, state: 'same', label: '相同', before: left, after: right })
    }
  }
  for (const right of target.captions) {
    if (!usedTarget.has(right.id)) rows.push({ key: `added-${right.id}`, state: 'added', label: '仅对比版本有', before: null, after: right })
  }
  const counts = { changed: 0, removed: 0, added: 0 }
  let timeShifted = 0
  for (const row of rows) {
    if (row.state !== 'same') counts[row.state]++
    else if (row.before && row.after && (row.before.startMs !== row.after.startMs || row.before.endMs !== row.after.endMs)) timeShifted++
  }
  const parts = []
  if (counts.changed) parts.push(`${counts.changed} 处文本修改`)
  if (counts.removed || counts.added) parts.push(`${counts.removed} 条仅基准有、${counts.added} 条仅对比有`)
  if (!parts.length) parts.push('字幕文本一致')
  if (timeShifted) parts.push(`另 ${timeShifted} 条片内起止秒随范围变化`)
  const summaryText = `字幕差异：${parts.join('；')}`
  return { base, target, metaChanges, rows, summaryText }
})

function unsavedEditSummary(): string {
  const project = localProject.value
  if (!project) return '当前未保存修改会被替换。'
  const parts: string[] = []
  if (firstId.value && hasUnsavedEditChanges.value) {
    parts.push('当前未保存的字幕/选段修改')
  }
  if (hasUnsavedIntent()) parts.push('未提交的项目目标修改')
  return parts.length ? `${parts.join('和')}会被替换；建议先下载需要的版本字幕或保存当前编辑。` : '当前未保存修改会被替换。'
}

function compareOptionLabel(item: RevisionSummary | { revision: number }): string {
  const row = history.value.find(entry => entry.revision === item.revision)
  if (row) {
    const tags = [row.revision === localProject.value?.revision ? '当前' : '', row.restorable ? '' : '目标已变更', row.restoredFromRevision ? `由第 ${row.restoredFromRevision} 版还原` : ''].filter(Boolean).join('，')
    return `第 ${row.revision} 版 · ${clock(row.inMs)}—${clock(row.outMs)}${tags ? '（' + tags + '）' : ''}`
  }
  return item.revision === localProject.value?.revision ? `第 ${item.revision} 版（当前）` : `第 ${item.revision} 版`
}

async function downloadHistorySrt(revision: number) {
  const project = localProject.value
  if (!project || historySrtRevision.value || saving.value) return
  const projectId = project.id
  historySrtRevision.value = revision
  historySrtMessage.value = ''
  historySrtError.value = false
  try {
    const response = await apiFetch(
      `/api/local/projects/${encodeURIComponent(projectId)}/revisions/${revision}/subtitles.srt`, { cache: 'no-store' })
    if (!response.ok) throw new Error('download failed')
    const text = await response.text()
    if (!text.trim() || !/^\d+\r?\n\d{2}:\d{2}:\d{2},\d{3} --> \d{2}:\d{2}:\d{2},\d{3}/m.test(text)) throw new Error('invalid SRT')
    if (localProject.value?.id !== projectId) return
    const url = URL.createObjectURL(new Blob([text], { type: 'text/srt;charset=utf-8' }))
    try {
      const anchor = document.createElement('a')
      anchor.href = url
      anchor.download = `cutflow-v${revision}.srt`
      document.body.appendChild(anchor)
      anchor.click()
      anchor.remove()
    } finally {
      window.setTimeout(() => URL.revokeObjectURL(url), 1000)
    }
    historySrtMessage.value = `已下载第 ${revision} 版字幕（cutflow-v${revision}.srt）。`
  } catch {
    historySrtError.value = true
    historySrtMessage.value = `第 ${revision} 版字幕下载失败（版本可能已不可访问或内容异常），未生成下载文件。`
  } finally {
    if (localProject.value?.id === projectId) historySrtRevision.value = 0
  }
}

async function loadHistory(append = false) {
  const project = localProject.value
  if (!project || historyLoading.value) return
  const generation = historyGeneration
  historyLoading.value = true
  try {
    const offset = append ? history.value.length : 0
    const response = await apiFetch(`/api/local/projects/${encodeURIComponent(project.id)}/revisions?limit=20&offset=${offset}`)
    if (!response.ok) throw new Error('无法读取版本历史。')
    const result = await response.json()
    if (generation !== historyGeneration) return
    if (result.currentRevision !== project.revision) { historyMessage.value = '项目版本已变化，请重新读取项目。'; return }
    history.value = append ? [...history.value, ...result.revisions] : result.revisions
    historyMore.value = result.hasMore
    historyMessage.value = ''
    if (!compareBase.value || compareBase.value === compareTarget.value) {
      const earlier = history.value.find(item => item.revision < (localProject.value?.revision || 0))
      compareBase.value = earlier?.revision || 0
    }
    if (!compareTarget.value) compareTarget.value = localProject.value?.revision || 0
  } catch {
    if (generation === historyGeneration) historyMessage.value = '无法读取版本历史，请重试。'
  } finally { if (generation === historyGeneration) historyLoading.value = false }
}

async function restoreHistory() {
  const project = localProject.value
  const target = selectedHistory.value
  if (!project || !target || saving.value || uploadBusy.value || analysisBusy.value) return
  if (hasOtherProjectRequest('restore', pendingRestore?.key, project.id)) {
    historyMessage.value = '该项目仍有未确认的操作，请先核对或移除线索。'; return
  }
  if (pendingSave || pendingIntent?.projectId === project.id) { historyMessage.value = '上次请求结果未知，请先重试原请求。'; return }
  const body = JSON.stringify({ intentId: project.intentId, baseRevision: project.revision, targetRevision: target })
  if (pendingRestore) {
    const pending = JSON.parse(pendingRestore.body)
    if (pendingRestore.projectId !== project.id || pending.intentId !== project.intentId || pending.targetRevision !== target) {
      historyMessage.value = '上次还原结果未知，请先恢复原项目并重试原请求。'
      return
    }
  }
  if (!window.confirm(`将第 ${target} 版还原为新版本？${unsavedEditSummary()}`)) return
  const request = pendingRestore ?? { projectId: project.id, key: crypto.randomUUID(), body }
  const recovery: ProjectRequestRecovery = { kind: 'restore', key: request.key, projectId: project.id }
  if (!rememberProjectRequest(recovery.kind, recovery.key, recovery.projectId)) {
    historyMessage.value = projectRequestStorageWarning.value || '无法保存请求恢复线索；还原未提交。'
    return
  }
  pendingRestore = request
  const inputSnapshot = inputVersion
  const editSnapshot = editVersion
  const analysisSnapshot = analysisGeneration
  saving.value = true
  historyMessage.value = ''
  try {
    const response = await apiFetch(`/api/local/projects/${encodeURIComponent(project.id)}/revisions/restore`, {
      method: 'POST', headers: { 'Content-Type': 'application/json', 'Idempotency-Key': pendingRestore.key }, body: pendingRestore.body })
    if (response.status >= 500) throw new Error('还原结果未知，请保持原项目并重试。')
    const result = await response.json().catch(() => { throw new Error('还原结果未知，请保持原项目并重试。') })
    if (!response.ok) {
      pendingRestore = null
      throw new Error(response.status === 409 ? '版本或目标已变化，请重新读取项目。' : (result.detail?.message || '还原失败。'))
    }
    if (!Number.isSafeInteger(result.revision) || result.revision <= 0) throw new Error('还原结果未知，请保持原项目并重试。')
    pendingRestore = null
    forgetProjectRequest(recovery)
    void loadProjects()
    if (inputSnapshot !== inputVersion || editSnapshot !== editVersion || analysisSnapshot !== analysisGeneration ||
        localProject.value?.id !== project.id || uploadBusy.value || analysisBusy.value) {
      if (localProject.value?.id === project.id && localProject.value.revision === project.revision) {
        localProject.value.revision = result.revision
        savedEditVersion = -1
      }
      historyMessage.value = `已还原为第 ${result.revision} 版；页面内容已变化，请重新读取项目。`
      return
    }
    restoreId.value = project.id
    saving.value = false
    await restoreProject()
    if (localProject.value?.id === project.id && localProject.value.revision === result.revision) {
      saveMessage.value = `已将第 ${target} 版还原为第 ${result.revision} 版，请重新生成样片。`
    }
  } catch (e) {
    historyMessage.value = e instanceof TypeError ? '还原结果未知，请保持原项目并重试。' : (e as Error).message
  } finally { saving.value = false }
}

watch([topic, keyword, duration, transcript], () => {
  inputVersion++
  searchStatus.value = ''
  rememberUnsavedInput()
  candidates.value = null
  diagnostics.value = null
  rankingMessage.value = ''
  submittedSentences.value = []
  firstId.value = ''
  validation.value = ''
  localProject.value = null
  pendingSave = null
  saveMessage.value = ''
  savedEditVersion = -1
  previewGeneration++
  window.clearTimeout(previewTimer)
  previewJob.value = ''
  previewReady.value = false
  pendingPreview = null
  exportGeneration++
  window.clearTimeout(exportTimer)
  exportJob.value = ''
  exportReady.value = false
  exportState.value = ''
  pendingExport = null
}, { flush: 'sync' })
watch(transcript, () => { analysisWarning.value = '' }, { flush: 'sync' })
watch([firstId, lastId, layout, captionStyle, highlightInput, captionEdits], () => {
  editVersion++
  validation.value = ''
  validationError.value = ''
  previewGeneration++
  window.clearTimeout(previewTimer)
  previewReady.value = false
  previewState.value = previewJob.value ? '编辑内容已变化，请保存后重新生成样片。' : ''
}, { deep: true, flush: 'sync' })
function checkSelectedKeyword() {
  const generation = ++keywordCheckGeneration
  window.clearTimeout(keywordCheckTimer)
  keywordCheckController?.abort()
  keywordCheckController = null
  if (!keyword.value || !selectedRange.value.valid) { keywordCheckState.value = 'idle'; return }
  keywordCheckState.value = 'checking'
  const body = JSON.stringify({ firstSentenceId: firstId.value, lastSentenceId: lastId.value,
    requiredKeyword: keyword.value, sentences: submittedSentences.value })
  keywordCheckTimer = window.setTimeout(async () => {
    const controller = new AbortController()
    keywordCheckController = controller
    const timeout = window.setTimeout(() => controller.abort(), 10000)
    try {
      const response = await apiFetch('/api/local/edit/keyword-check', { method: 'POST',
        headers: { 'Content-Type': 'application/json' }, body, signal: controller.signal })
      const result = await response.json()
      if (generation !== keywordCheckGeneration) return
      if (!response.ok || typeof result?.matched !== 'boolean') throw new Error('Keyword check failed')
      keywordCheckState.value = result.matched ? 'matched' : 'missing'
    } catch {
      if (generation === keywordCheckGeneration) keywordCheckState.value = 'error'
    } finally {
      window.clearTimeout(timeout)
      if (keywordCheckController === controller) keywordCheckController = null
    }
  }, 200)
}
watch([firstId, lastId, keyword, submittedSentences], checkSelectedKeyword, { flush: 'sync' })
function confirmSelectionReplacement(first: string, last: string) {
  if (!firstId.value) return true
  const editedCaption = submittedSentences.value.some(s => captionEdits.value[s.id] !== undefined && captionEdits.value[s.id] !== s.text)
  if (firstId.value === first && lastId.value === last && !editedCaption) return true
  return window.confirm(`切换片段会重置当前首尾句和字幕修改。${localProject.value ? '已保存的版本不会改变。' : ''}继续吗？`)
}
function choose(candidate: Candidate) {
  if (!confirmSelectionReplacement(candidate.firstSentenceId, candidate.lastSentenceId)) return
  firstId.value = candidate.firstSentenceId
  lastId.value = candidate.lastSentenceId
  captionEdits.value = Object.fromEntries(submittedSentences.value.map(s => [s.id, s.text]))
  void nextTick(() => editorHeading.value?.focus())
}
function chooseManually() {
  const sentences = submittedSentences.value
  if (!sentences.length) return
  if (!confirmSelectionReplacement(sentences[0]!.id, sentences[sentences.length - 1]!.id)) return
  firstId.value = sentences[0]!.id
  lastId.value = sentences[sentences.length - 1]!.id
  captionEdits.value = Object.fromEntries(sentences.map(s => [s.id, s.text]))
  void nextTick(() => editorHeading.value?.focus())
}

function beginIntentEdit() {
  const project = localProject.value
  if (!project) return
  const pending = pendingIntent?.projectId === project.id ? JSON.parse(pendingIntent.body) : null
  intentTopic.value = pending?.topic ?? topic.value
  intentKeyword.value = pending?.requiredKeyword ?? keyword.value
  intentDuration.value = pending?.targetSec ?? duration.value
  intentMessage.value = pending ? '上次更新结果未知，请重试原请求。' : ''
  editingIntent.value = true
}

function closeIntentEdit() {
  if (hasUnsavedIntent() && !window.confirm('收起后未提交的目标修改将丢失，继续吗？')) return
  editingIntent.value = false
}

async function updateProjectIntent() {
  const project = localProject.value
  if (!project || saving.value || uploadBusy.value || analysisBusy.value) return
  if (hasOtherProjectRequest('intent', pendingIntent?.key, project.id)) {
    intentMessage.value = '该项目仍有未确认的操作，请先核对或移除线索。'; return
  }
  if (!intentTopic.value.trim()) { intentMessage.value = '请填写主题。'; return }
  if (pendingSave || pendingRestore || pendingPreview || pendingExport) {
    intentMessage.value = '上次请求结果未知，请先重试原请求。'
    return
  }
  const desired = { baseIntentId: project.intentId, topic: intentTopic.value, targetSec: intentDuration.value,
    requiredKeyword: intentKeyword.value }
  if (pendingIntent) {
    const pending = JSON.parse(pendingIntent.body)
    if (pendingIntent.projectId !== project.id || pending.topic !== desired.topic ||
        pending.targetSec !== desired.targetSec || pending.requiredKeyword !== desired.requiredKeyword) {
      intentMessage.value = '上次更新结果未知，请恢复原项目并重试原请求。'
      return
    }
  }
  if (!window.confirm('更新目标后，旧页面不能继续保存或导出旧目标。当前未保存编辑不会保留，继续吗？')) return
  const request = pendingIntent ?? { projectId: project.id, key: crypto.randomUUID(), body: JSON.stringify(desired) }
  const recovery: ProjectRequestRecovery = { kind: 'intent', key: request.key, projectId: project.id }
  if (!rememberProjectRequest(recovery.kind, recovery.key, recovery.projectId)) {
    intentMessage.value = projectRequestStorageWarning.value || '无法保存请求恢复线索；目标未更新。'
    return
  }
  pendingIntent = request
  const inputSnapshot = inputVersion
  const editSnapshot = editVersion
  const analysisSnapshot = analysisGeneration
  const projectId = project.id
  saving.value = true
  intentMessage.value = ''
  try {
    const response = await apiFetch(`/api/local/projects/${encodeURIComponent(projectId)}/intent`, {
      method: 'POST', headers: { 'Content-Type': 'application/json', 'Idempotency-Key': pendingIntent.key }, body: pendingIntent.body })
    if (response.status >= 500) { intentMessage.value = '更新结果未知，请保持原目标并重试。'; return }
    if (!response.ok) {
      pendingIntent = null
      throw new Error(response.status === 409 ? '项目目标已变化，请重新读取项目。' : '目标无效，请检查主题和时长。')
    }
    const result = await response.json()
    if (typeof result?.intentId !== 'string' || !/^[a-f0-9]{32}$/.test(result.intentId))
      throw new Error('更新结果未知，请保持原目标并重试。')
    pendingIntent = null
    forgetProjectRequest(recovery)
    void loadProjects()
    if (localProject.value?.id === projectId) {
      localProject.value = { ...localProject.value, hasCurrentRevision: false }
      savedEditVersion = -1
    }
    previewGeneration++; exportGeneration++
    window.clearTimeout(previewTimer); window.clearTimeout(exportTimer)
    previewJob.value = ''; previewReady.value = false; exportJob.value = ''; exportReady.value = false
    if (inputSnapshot !== inputVersion || editSnapshot !== editVersion || analysisSnapshot !== analysisGeneration ||
        localProject.value?.id !== projectId || uploadBusy.value || analysisBusy.value) {
      if (localProject.value?.id === projectId) localProject.value = null
      restoreMessage.value = '目标已更新，但页面内容已变化。请按项目编号重新读取后继续。'
      return
    }
    restoreId.value = projectId
    saving.value = false
    await restoreProject()
    if (localProject.value?.id === projectId) restoreMessage.value = '已读取当前项目目标，请重新查找候选并保存新版本。'
  } catch (e) {
    intentMessage.value = e instanceof TypeError ? '更新结果未知，请保持原目标并重试。' : (e as Error).message
  } finally { saving.value = false }
}

async function createProject() {
  if (saving.value || !submittedSentences.value.length) return
  if (hasOtherProjectRequest('create', pendingCreate?.key)) {
    saveMessage.value = '仍有未确认的创建请求，请先核对或移除线索。'; return
  }
  saving.value = true
  saveMessage.value = ''
  const snapshot = inputVersion
  const analysisSnapshot = analysisGeneration
  try {
    const sentences = submittedSentences.value
    const body = JSON.stringify({ durationMs: Math.max(...sentences.map(s => s.endMs)), requiredKeyword: keyword.value, topic: topic.value, targetSec: duration.value,
      uploadId: uploadedId.value || null, sentences, cues: sentences })
    if (pendingCreate && pendingCreate.body !== body) throw new Error('上次创建结果未知，请恢复原内容后重试。')
    const request = pendingCreate ?? { key: crypto.randomUUID(), body }
    const recovery: ProjectRequestRecovery = { kind: 'create', key: request.key }
    if (!rememberProjectRequest(recovery.kind, recovery.key)) {
      throw new Error(projectRequestStorageWarning.value || '无法保存请求恢复线索；项目未创建。')
    }
    pendingCreate = request
    const response = await apiFetch('/api/local/projects', { method: 'POST',
      body: pendingCreate.body, headers: { 'Content-Type': 'application/json', 'Idempotency-Key': pendingCreate.key } })
    if (response.status >= 500) throw new Error('创建结果未知，请直接重试当前内容；如持续失败，请检查本地服务。')
    if (!response.ok) { pendingCreate = null; throw new Error('创建失败，请检查转写。') }
    const project = await response.json().catch(() => { throw new Error('创建结果未知，请直接重试当前内容。') })
    if (snapshot !== inputVersion || analysisSnapshot !== analysisGeneration) return
    if (typeof project.id !== 'string' || !/^[0-9a-f]{32}$/.test(project.id) ||
        typeof project.intentId !== 'string' || !/^[0-9a-f]{32}$/.test(project.intentId)) {
      throw new Error('创建结果未知，请直接重试当前内容。')
    }
    localProject.value = { ...project, hasCurrentRevision: false }
    rememberProject(project.id)
    void loadProjects()
    pendingCreate = null
    pendingSave = null
    forgetProjectRequest(recovery)
    saveMessage.value = '本地项目已创建，当前为第 0 版。'
  } catch (e) {
    if (snapshot === inputVersion) saveMessage.value = e instanceof TypeError ? '创建结果未知，请直接重试当前内容。' : (e as Error).message
  } finally { saving.value = false }
}
function parsedHighlightWords(): string[] {
  const seen = new Set<string>()
  for (const part of highlightInput.value.split(/[\s,，、;；]+/)) {
    const word = part.trim()
    if (word) seen.add(word)
  }
  return [...seen]
}

async function saveRevision() {
  const project = localProject.value
  if (!project || !firstId.value || saving.value || !canSaveSelection.value) return
  if (hasOtherProjectRequest('save', pendingSave?.key, project.id)) {
    saveMessage.value = '该项目仍有未确认的操作，请先核对或移除线索。'; return
  }
  if (pendingRestore?.projectId === project.id || pendingIntent?.projectId === project.id) { saveMessage.value = '上次请求结果未知，请先重试原请求。'; return }
  if (selectedRange.value.outsideEdits && !window.confirm(`有 ${selectedRange.value.outsideEdits} 条已修改的字幕不在所选范围内，本次保存不会包含这些修改。继续吗？`)) return
  const sentences = submittedSentences.value
  const first = sentences.findIndex(s => s.id === firstId.value)
  const last = sentences.findIndex(s => s.id === lastId.value)
  const captionOverrides = sentences.filter((s, i) => i >= first && i <= last && captionEdits.value[s.id] !== s.text)
    .map(s => ({ cueId: s.id, text: captionEdits.value[s.id] }))
  const body = JSON.stringify({ intentId: project.intentId, baseRevision: project.revision,
    firstSentenceId: firstId.value, lastSentenceId: lastId.value, layout: layout.value,
    style: captionStyle.value, highlightWords: parsedHighlightWords(), captionOverrides })
  if (pendingSave && pendingSave.body !== body) {
    saveMessage.value = '上次保存结果未知，请先恢复原编辑内容并重试。'
    return
  }
  const request = pendingSave ?? { key: crypto.randomUUID(), body }
  const recovery: ProjectRequestRecovery = { kind: 'save', key: request.key, projectId: project.id }
  if (!rememberProjectRequest(recovery.kind, recovery.key, recovery.projectId)) {
    saveMessage.value = projectRequestStorageWarning.value || '无法保存请求恢复线索；片段未提交。'
    return
  }
  pendingSave = request
  saving.value = true
  const snapshot = inputVersion
  const editSnapshot = editVersion
  try {
    const response = await apiFetch(`/api/local/projects/${project.id}/revisions`, { method: 'POST',
      headers: { 'Content-Type': 'application/json', 'Idempotency-Key': pendingSave.key }, body: pendingSave.body })
    if (response.status >= 500) throw new Error('保存结果未知，请直接重试当前内容。')
    const result = await response.json().catch(() => { throw new Error('保存结果未知，请直接重试当前内容。') })
    if (snapshot !== inputVersion) return
    if (!response.ok) {
      pendingSave = null
      throw new Error(response.status === 409 ? '版本或目标已变化，请重新读取项目。' : (result.detail?.message || '保存失败，请检查片段。'))
    }
    if (!Number.isSafeInteger(result.revision) || result.revision <= 0) throw new Error('保存结果未知，请直接重试当前内容。')
    project.revision = result.revision
    project.hasCurrentRevision = true
    if (editSnapshot === editVersion && result.edit) baselineFromEdit(project.id, result.revision, result.edit)
    void loadProjects()
    if (editSnapshot === editVersion) savedEditVersion = editVersion
    previewGeneration++
    window.clearTimeout(previewTimer)
    previewJob.value = ''
    previewReady.value = false
    pendingPreview = null
    pendingSave = null
    forgetProjectRequest(recovery)
    saveMessage.value = editSnapshot === editVersion ? `已保存第 ${result.revision} 版。尚未生成视频。` : `已保存第 ${result.revision} 版，当前更改尚未保存。`
  } catch (e) {
    if (snapshot === inputVersion) saveMessage.value = e instanceof TypeError ? '保存结果未知，请直接重试当前内容。' : (e as Error).message
  } finally { saving.value = false }
}
async function validateEdit() {
  if (!firstId.value || validating.value || !selectedRange.value.valid) return
  validating.value = true
  validationError.value = ''
  validation.value = ''
  const snapshot = editVersion
  const sentences = submittedSentences.value
  const first = sentences.findIndex(s => s.id === firstId.value)
  const last = sentences.findIndex(s => s.id === lastId.value)
  const overrides = sentences.filter((s, i) => i >= first && i <= last && captionEdits.value[s.id] !== s.text)
    .map(s => ({ cueId: s.id, text: captionEdits.value[s.id] }))
  try {
    const response = await apiFetch('/api/local/edit/validate', { method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ durationMs: Math.max(...sentences.map(s => s.endMs)), firstSentenceId: firstId.value, lastSentenceId: lastId.value,
        requiredKeyword: keyword.value, layout: layout.value, style: captionStyle.value, highlightWords: parsedHighlightWords(),
        sentences, cues: sentences.map(s => ({ ...s })), captionOverrides: overrides }) })
    const result = await response.json()
    if (snapshot !== editVersion) return
    if (!response.ok) throw new Error(typeof result.detail?.message === 'string' ? result.detail.message : '片段校验失败，请检查内容。')
    validation.value = `校验通过 · ${clock(result.source.inMs)} — ${clock(result.source.outMs)} · ${result.captions.length} 条字幕。当前结果尚未保存或生成视频。`
  } catch (e) {
    if (snapshot === editVersion) validationError.value = e instanceof TypeError ? '无法连接本地服务。' : (e as Error).message
  } finally { validating.value = false }
}
function selectVideo(event: Event) {
  const input = event.target as HTMLInputElement
  const file = input.files?.[0]
  if (!file) return
  if (saving.value || uploadBusy.value || analysisBusy.value || previewBusy.value || exportBusy.value || previewCancelBusy.value || exportCancelBusy.value) {
    input.value = ''
    return
  }
  const uncertainWarning = uncertainRequestWarning()
  const hasWork = !!(selectedFile.value || uploadedId.value || transcript.value || localProject.value || analysisJob.value || uncertainWarning)
  if (hasWork && !window.confirm(`更换视频会清除当前转写、片段编辑和项目关联，未保存的修改将丢失。已保存的项目可从列表重新打开，后台任务不会自动取消。${uncertainWarning}\n\n继续吗？`)) {
    input.value = ''
    return
  }
  inputVersion++
  uploadTranscode.value = null
  transcodeCopyState.value = ''
  transcript.value = ''
  submittedSentences.value = []
  candidates.value = null
  diagnostics.value = null
  firstId.value = ''
  lastId.value = ''
  captionEdits.value = {}
  localProject.value = null
  editingIntent.value = false
  previewGeneration++; exportGeneration++
  window.clearTimeout(previewTimer); window.clearTimeout(exportTimer)
  previewJob.value = ''; previewReady.value = false; previewState.value = ''; pendingPreview = null
  exportJob.value = ''; exportReady.value = false; exportState.value = ''; pendingExport = null
  discardPendingRequests()
  saveMessage.value = ''
  try { localStorage.removeItem(recentProjectKey); localStorage.removeItem(recentAnalysisKey) } catch { /* Storage may be disabled. */ }
  syncDeepLink()
  selectedFile.value = file
  rememberUnsavedInput()
  uploadAuthorized.value = false
  uploadMessage.value = ''
  uploadProgress.value = 0
  uploadedId.value = ''
  analysisGeneration++
  window.clearTimeout(analysisTimer)
  analysisJob.value = ''
  analysisState.value = ''
  analysisWarning.value = ''
  recoveredAnalysis.value = null
  if (mediaUrl.value) URL.revokeObjectURL(mediaUrl.value)
  mediaUrl.value = URL.createObjectURL(file)
}
function sourceMetadata(event: Event) {
  sourceError.value = ''
  const seconds = (event.target as HTMLVideoElement).duration
  selectedDuration.value = selectedFile.value && Number.isFinite(seconds) && seconds > 0 ? seconds : null
}
function sourcePlaybackError() {
  candidateQueueActive.value = false
  candidatePlayingKey.value = ''
  selectedDuration.value = null
  contextPlaybackGeneration++
  contextPlaybackEnd.value = null
  contextPlaybackMessage.value = ''
  sourceError.value = selectedFile.value && !uploadedId.value
    ? (selectedSizeError.value ? '无法在本机读取或播放该视频。' : '无法在本机读取或播放该视频；仍可上传，由服务端检查格式。')
    : '原片无法播放，请检查素材是否存在及浏览器是否支持该格式。'
}
function hashFile(file: File): Promise<string> {
  return new Promise((resolve, reject) => {
    const worker = new Worker(new URL('./hash.worker.ts', import.meta.url), { type: 'module' })
    worker.onmessage = (event) => {
      if (event.data.error) { worker.terminate(); reject(new Error(event.data.error)) }
      else if (event.data.digest) { worker.terminate(); resolve(event.data.digest) }
      else uploadMessage.value = `正在校验文件 ${Math.round(event.data.progress / file.size * 100)}%`
    }
    worker.onerror = () => { worker.terminate(); reject(new Error('文件校验失败。')) }
    worker.postMessage(file)
  })
}

type UploadSession = { key?: string; id?: string; legacySnapshot?: string }
const volatileUploadRecords = new Map<string, string | null>()
const unpersistedUploadRecords = new Set<string>()
function readUploadRecord(key: string, preserveOnRemoval = false): string | null {
  if (unpersistedUploadRecords.has(key)) return volatileUploadRecords.get(key) ?? null
  try {
    const value = localStorage.getItem(key)
    if (value === null && preserveOnRemoval && volatileUploadRecords.has(key)) return volatileUploadRecords.get(key) ?? null
    volatileUploadRecords.set(key, value)
    return value
  } catch {
    uploadStorageWarning.value = '浏览器无法保存上传进度；本页面可继续，刷新后未完成的上传可能无法恢复。'
    return volatileUploadRecords.get(key) ?? null
  }
}
function writeUploadRecord(key: string, value: UploadSession | null) {
  const encoded = value === null ? null : JSON.stringify(value)
  volatileUploadRecords.set(key, encoded)
  try {
    if (encoded === null) localStorage.removeItem(key)
    else localStorage.setItem(key, encoded)
    unpersistedUploadRecords.delete(key)
  } catch {
    unpersistedUploadRecords.add(key)
    uploadStorageWarning.value = '浏览器无法保存上传进度；本页面可继续，刷新后未完成的上传可能无法恢复。'
  }
}
function parseUploadRecord(raw: string | null): UploadSession | null {
  if (!raw) return null
  try {
    const data: unknown = raw.startsWith('{') ? JSON.parse(raw) : { key: crypto.randomUUID(), id: raw }
    if (!data || typeof data !== 'object' || Array.isArray(data)) return null
    const record = data as UploadSession
    if (record.key !== undefined && (typeof record.key !== 'string' || !/^[a-zA-Z0-9-]{1,128}$/.test(record.key))) return null
    if (record.id !== undefined && (typeof record.id !== 'string' || !/^[a-f0-9]{32}$/.test(record.id))) return null
    if (record.id && !record.key) return null
    if (record.legacySnapshot !== undefined && (typeof record.legacySnapshot !== 'string' || record.legacySnapshot.length > 1024)) return null
    if (!record.key && !record.legacySnapshot) return null
    return { key: record.key, id: record.id, legacySnapshot: record.legacySnapshot }
  } catch { return null }
}
function validUploadOffset(value: unknown, size: number): value is number {
  return typeof value === 'number' && Number.isSafeInteger(value) && value >= 0 && value <= size
}
function selectTranscodeText(event: Event) {
  const target = event.target
  if (target instanceof HTMLTextAreaElement) target.select()
}
async function copyTranscodeCommand() {
  const text = transcodeCommandText.value
  if (!text) return
  try {
    if (!navigator.clipboard) throw new Error('no clipboard')
    await navigator.clipboard.writeText(text)
    transcodeCopyState.value = '已复制到剪贴板。'
  } catch {
    transcodeBox.value?.focus()
    transcodeBox.value?.select()
    transcodeCopyState.value = '已为你选中命令文本，请长按或使用 Ctrl+C 复制。'
  }
}

async function uploadVideo() {
  const file = selectedFile.value
  if (!file || uploadBusy.value) return
  if (!uploadAuthorized.value) { uploadMessage.value = '请先确认有权处理该视频。'; return }
  if (file.size < 1 || file.size > 1024 ** 3) { uploadMessage.value = '文件大小需大于 0 且不超过 1 GiB。'; return }
  uploadBusy.value = true
  uploadMessage.value = '正在准备上传…'
  uploadTranscode.value = null
  transcodeCopyState.value = ''
  try {
    const digest = await hashFile(file)
    if (typeof sessionIdentity !== 'string') throw new Error('无法确认当前账号，请重新登录后重试。')
    const legacyKey = `cutflow-upload:${digest}:${file.size}`
    const key = `cutflow-upload:v2:${sessionIdentity}:${digest}:${file.size}`
    let session = parseUploadRecord(readUploadRecord(key, true)) ?? {}
    let fromLegacy = false
    if (!session.key) {
      const legacyRaw = readUploadRecord(legacyKey)
      if (legacyRaw && legacyRaw.length <= 1024 && legacyRaw !== session.legacySnapshot) {
        const legacy = parseUploadRecord(legacyRaw)
        session = { ...legacy, legacySnapshot: legacyRaw }
        fromLegacy = !!legacy?.id
      }
    }
    if (!session.key) session.key = crypto.randomUUID()
    const finishRecord = () => writeUploadRecord(key, session.legacySnapshot ? { legacySnapshot: session.legacySnapshot } : null)
    let id = session.id ?? null
    let offset = 0
    if (id) {
      const status = await apiFetch(`/api/local/uploads/${id}`)
      if (status.status === 404 || status.status === 410) {
        id = null; session = { key: crypto.randomUUID(), legacySnapshot: session.legacySnapshot }
      }
      else if (!status.ok) throw new Error('无法读取上传进度。')
      else {
        const info = await status.json().catch(() => { throw new Error('上传进度响应异常，请重试。') })
        if (typeof info.sha256 !== 'string' || !/^[a-f0-9]{64}$/.test(info.sha256))
          throw new Error('上传服务版本过旧或状态异常，请更新本地服务后重试。')
        if (info.sha256 !== digest || info.size !== file.size) {
          id = null; session = { key: crypto.randomUUID(), legacySnapshot: session.legacySnapshot }
        } else if (!validUploadOffset(info.offset, file.size) || !['OPEN', 'COMPLETE'].includes(info.state) ||
            (info.state === 'COMPLETE' && info.offset !== file.size)) throw new Error('上传进度响应异常，请重试。')
        else {
          offset = info.offset
          if (fromLegacy) writeUploadRecord(key, session)
          if (info.state === 'COMPLETE') { uploadedId.value = id; finishRecord(); uploadMessage.value = '素材已上传并通过格式检查。'; return }
        }
      }
    }
    if (!id) {
      writeUploadRecord(key, session)
      const requestKey = session.key
      if (!requestKey) throw new Error('无法保存上传会话，请重试。')
      const response = await apiFetch('/api/local/uploads', { method: 'POST', headers: { 'Content-Type': 'application/json', 'Idempotency-Key': requestKey },
        body: JSON.stringify({ size: file.size, sha256: digest, joinExisting: true }) })
      if (response.status === 404 || response.status === 410) { finishRecord(); throw new Error('上传会话已失效，请重试重新开始。') }
      if (response.status === 409) {
        const detail = await response.json().catch(() => null)
        if (detail?.detail?.code === 'IDEMPOTENCY_CONFLICT' || detail?.detail?.code === 'UPLOAD_CLOSED') {
          finishRecord()
          throw new Error('续传记录已失效或与所选文件不匹配，请重试新建上传。')
        }
      }
      if (!response.ok) throw new Error(response.status === 503 ? '本地上传存储尚未配置。' : '创建上传会话失败。')
      const created = await response.json().catch(() => { throw new Error('上传会话响应异常，请重试恢复进度。') })
      if (typeof created.id !== 'string' || !/^[a-f0-9]{32}$/.test(created.id) || !validUploadOffset(created.offset, file.size))
        throw new Error('上传会话响应异常，请重试恢复进度。')
      id = created.id
      offset = created.offset
      session.id = created.id
      writeUploadRecord(key, session)
    }
    if (!id) throw new Error('上传会话响应异常，请重试恢复进度。')
    let conflicts = 0
    while (offset < file.size) {
      uploadMessage.value = `正在上传 ${Math.round(offset / file.size * 100)}%`
      uploadProgress.value = Math.round(offset / file.size * 100)
      const chunk = file.slice(offset, offset + 4 * 1024 * 1024)
      const response = await apiFetch(`/api/local/uploads/${id}`, { method: 'PATCH',
        headers: { 'Content-Type': 'application/octet-stream', 'Upload-Offset': String(offset) }, body: chunk })
      if (!response.ok) {
        if (response.status === 409) {
          const detail = await response.json().catch(() => null)
          if (detail?.detail?.code === 'DATA_MISSING')
            throw new Error('上传文件缺失或截短，请停止续传并联系本机管理员核查。会话到期后仍会清理。')
          if (detail?.detail?.code === 'PREFIX_CORRUPT' || detail?.detail?.code === 'INTEGRITY_STATE_INVALID')
            throw new Error('上传前缀或校验记录异常，请停止续传并联系本机管理员核查。会话到期后仍会清理。')
          if (detail?.detail?.code === 'OFFSET_CONFLICT' || detail?.detail?.code === 'UPLOAD_CLOSED') {
            if (++conflicts > 8) throw new Error('多个标签页正在上传，请稍后重试以恢复进度。')
            const status = await apiFetch(`/api/local/uploads/${id}`)
            if (status.status === 404 || status.status === 410) {
              finishRecord()
              throw new Error('上传会话已关闭，请重试重新开始。')
            }
            if (!status.ok) throw new Error('无法读取上传进度，请重试。')
            const info = await status.json().catch(() => { throw new Error('上传进度响应异常，请重试。') })
            if (info.sha256 !== digest || info.size !== file.size || !validUploadOffset(info.offset, file.size) ||
                !['OPEN', 'COMPLETE'].includes(info.state) || (info.state === 'COMPLETE' && info.offset !== file.size))
              throw new Error('上传进度响应异常，请重试。')
            if (info.state === 'COMPLETE') {
              uploadedId.value = id; finishRecord(); uploadMessage.value = '素材已上传并通过格式检查。'; return
            }
            if (info.offset <= offset) throw new Error('上传偏移已变化，请重试以恢复进度。')
            offset = info.offset
            continue
          }
        }
        throw new Error(response.status === 409 ? '上传偏移已变化，请重试以恢复进度。' : '上传中断，请重试以恢复进度。')
      }
      const result = await response.json().catch(() => { throw new Error('上传进度响应异常，请重试。') })
      if (!validUploadOffset(result.offset, file.size) || result.offset !== offset + chunk.size)
        throw new Error('上传进度响应异常，请重试。')
      offset = result.offset
    }
    uploadProgress.value = 100
    uploadMessage.value = '正在检查媒体格式…'
    const finish = await apiFetch(`/api/local/uploads/${id}/finish`, { method: 'POST' })
    if (!finish.ok) {
      const result = await finish.json()
      const detail = result?.detail
      if (detail?.code === 'DIGEST_MISMATCH')
        throw new Error('上传内容校验不一致，请停止续传并联系本机管理员核查。会话到期后仍会清理。')
      if (finish.status === 422 && detail && typeof detail.ffmpegCommand === 'string' && detail.ffmpegCommand) {
        uploadTranscode.value = {
          hint: typeof detail.transcodeHint === 'string' ? detail.transcodeHint : '',
          command: detail.ffmpegCommand,
          powershell: typeof detail.powershellCommand === 'string' && detail.powershellCommand ? detail.powershellCommand : detail.ffmpegCommand,
        }
        transcodeCopyState.value = ''
      }
      if (finish.status === 422) {
        try {
          const discarded = await apiFetch(`/api/local/uploads/${id}`, { method: 'DELETE' })
          if (discarded.ok || discarded.status === 404) finishRecord()
          else throw new Error('cleanup failed')
        } catch {
          throw new Error(`${result.detail?.message || '素材检查失败，请确认文件格式。'} 原临时文件等待后台清理，可重试上传。`)
        }
      }
      throw new Error(result.detail?.message || '素材检查失败，请确认文件格式。')
    }
    finishRecord()
    uploadedId.value = id
    uploadMessage.value = '素材已上传并通过格式检查。当前尚未关联剪辑项目。'
  } catch (e) {
    uploadMessage.value = e instanceof TypeError ? '网络中断，请重试以恢复进度。' : (e as Error).message
  } finally { uploadBusy.value = false }
}
onBeforeUnmount(() => { window.removeEventListener('beforeunload', warnBeforeUnload); window.clearInterval(projectCheckTimer); window.removeEventListener('storage', onSessionStorageChange); window.removeEventListener('pagehide', onPageHide); window.removeEventListener('pageshow', onPageShow); document.removeEventListener('visibilitychange', onSessionVisibilityChange); window.visualViewport?.removeEventListener('resize', keepCaptionVisible); window.cancelAnimationFrame(captionViewportFrame); sessionChannel?.close(); analysisGeneration++; previewGeneration++; exportGeneration++; keywordCheckGeneration++; keywordCheckController?.abort(); window.clearTimeout(keywordCheckTimer); window.clearTimeout(analysisTimer); window.clearTimeout(previewTimer); window.clearTimeout(exportTimer); if (mediaUrl.value) URL.revokeObjectURL(mediaUrl.value) })
function taskStage(stage: string, kind: 'analyze' | 'preview' | 'export') {
  const labels: Record<string, string> = {
    starting: '准备任务', probe: '检查素材', extract_audio: '提取音频', transcribe: '识别语音',
    select: '查找候选片段', render: kind === 'preview' ? '生成样片' : '生成高清成片', verify: '检查视频质量'
  }
  return labels[stage] || '处理'
}

function elapsedSuffix(job: { elapsedSeconds?: unknown }) {
  const seconds = job?.elapsedSeconds
  if (typeof seconds !== 'number' || !Number.isFinite(seconds) || seconds < 0) return ''
  const total = Math.floor(seconds)
  const minutes = Math.floor(total / 60)
  const remain = total % 60
  return `，已耗时 ${minutes ? `${minutes} 分 ${remain} 秒` : `${remain} 秒`}`
}

function attemptSuffix(job: { attempt?: unknown }) {
  const attempt = job?.attempt
  return typeof attempt === 'number' && Number.isFinite(attempt) && attempt > 1 ? `，第 ${attempt} 次尝试` : ''
}

async function pollExport(jobId: string, generation: number, revision: number) {
  window.clearTimeout(exportTimer)
  try {
    const response = await apiFetch(`/api/local/jobs/${jobId}`)
    if (!response.ok) throw new Error('无法读取导出状态。')
    const job = await response.json()
    if (generation !== exportGeneration) return
    exportJobStatus.value = job.state
    if (job.state === 'SUCCEEDED') {
      const historical = job.renderVersionCompatible === false
      const media = await apiFetch(`/api/local/jobs/${jobId}/media`, { headers: { Range: 'bytes=0-0' }, cache: 'no-store' })
      if (generation !== exportGeneration) return
      if (!media.ok) { exportReady.value = false; exportState.value = '成片文件无法读取，请重新导出。'; return }
      exportReady.value = true
      exportState.value = historical ? `第 ${revision} 版成片使用旧版渲染配置，可查看和下载；如需新配置，请重新生成样片并导出。` : `第 ${revision} 版导出完成。`
      return
    }
    if (job.state === 'FAILED' || job.state === 'CANCELLED') {
      exportReady.value = false
      exportState.value = job.state === 'FAILED' && job.result?.code === 'RENDER_VERSION_MISMATCH'
        ? '渲染器版本不匹配，请重新导出。'
        : job.result?.stage === 'artifact_missing' ? '之前的成片文件已丢失，请重新导出。' : `第 ${revision} 版导出${job.state === 'FAILED' ? '失败' : '已取消'}。`
      return
    }
    exportState.value = job.state === 'RUNNING' ? `第 ${revision} 版：正在${taskStage(job.stage, 'export')}${elapsedSuffix(job)}${attemptSuffix(job)}。` :
      job.stage === 'waiting_retry' ? `第 ${revision} 版等待自动重试${elapsedSuffix(job)}${attemptSuffix(job)}。` : `第 ${revision} 版等待导出${elapsedSuffix(job)}${attemptSuffix(job)}。`
    exportTimer = window.setTimeout(() => pollExport(jobId, generation, revision), 2000)
  } catch {
    if (generation === exportGeneration) exportState.value = '导出状态读取失败，请刷新状态。'
  }
}
async function downloadSubtitles() {
  const project = localProject.value
  if (!project || !project.hasCurrentRevision || subtitleDownloadBusy.value) return
  const projectId = project.id
  const revision = project.revision
  subtitleDownloadBusy.value = true
  subtitleDownloadState.value = ''
  try {
    const response = await apiFetch(
      `/api/local/projects/${encodeURIComponent(projectId)}/revisions/${revision}/subtitles.srt`,
      { cache: 'no-store' })
    if (!response.ok) throw new Error('SRT download failed')
    const text = await response.text()
    if (!text.trim()) throw new Error('SRT is empty')
    const url = URL.createObjectURL(new Blob([text], { type: 'text/srt;charset=utf-8' }))
    try {
      const anchor = document.createElement('a')
      anchor.href = url
      anchor.download = `cutflow-v${revision}.srt`
      document.body.appendChild(anchor)
      anchor.click()
      anchor.remove()
    } finally {
      window.setTimeout(() => URL.revokeObjectURL(url), 1000)
    }
    subtitleDownloadState.value = `第 ${revision} 版字幕已下载（与当前保存的字幕修改一致，时间从片段开头计）。`
  } catch {
    subtitleDownloadState.value = '字幕下载失败，请刷新后重试。'
  } finally {
    subtitleDownloadBusy.value = false
  }
}

async function requestExport() {
  const project = localProject.value
  if (!project || !project.hasCurrentRevision || !previewReady.value || !previewJob.value || exportBusy.value || exportCancelBusy.value) return
  if (pendingRetries.has(exportJob.value)) { exportState.value = '上次重试结果未知，请先重试原请求。'; return }
  if (pendingIntent?.projectId === project.id) { exportState.value = '目标更新结果未知，请先重试目标更新。'; return }
  if (hasUnsavedEditChanges.value) { exportState.value = '请先保存当前编辑并生成样片。'; return }
  if (exportPreviewBlocking.value) { exportState.value = exportPreviewBlocking.value; return }
  if (!window.confirm(exportConfirmation(project.revision, project.expiresAt))) return
  const body = JSON.stringify({ intentId: project.intentId, revision: project.revision, previewJobId: previewJob.value, confirmed: true })
  if (pendingExport && pendingExport.body !== body) { exportState.value = '上次导出请求结果未知，请先恢复原版本后重试。'; return }
  pendingExport ??= { key: crypto.randomUUID(), body }
  exportBusy.value = true
  const generation = ++exportGeneration
  const revision = project.revision
  window.clearTimeout(exportTimer)
  try {
    const response = await apiFetch(`/api/local/projects/${project.id}/exports`, { method: 'POST',
      headers: { 'Content-Type': 'application/json', 'Idempotency-Key': pendingExport.key }, body: pendingExport.body })
    if (response.status >= 500) throw new Error('导出请求结果未知，请直接重试。')
    const result = await response.json().catch(() => { throw new Error('导出请求结果未知，请直接重试。') })
    if (generation !== exportGeneration) return
    if (!response.ok) {
      pendingExport = null
      const code = result.detail?.code
      throw new Error(code === 'EXECUTION_NOT_STOPPED' ? '原导出任务尚未确认退出，请稍后重试。' : code === 'PREVIEW_VERSION_MISMATCH'
        ? '样片由旧版渲染配置生成，请重新生成并确认。' : code === 'PREVIEW_MISMATCH' ? '样片已不可用，请重新生成并确认。'
        : code === 'INTENT_CONFLICT' || code === 'REVISION_CONFLICT'
        ? '项目版本或目标已变化，请重新读取项目。' : '导出请求失败，请检查当前版本和样片。')
    }
    if (typeof result.jobId !== 'string' || !/^[0-9a-f]{32}$/.test(result.jobId)) throw new Error('导出请求结果未知，请直接重试。')
    pendingExport = null
    exportJob.value = result.jobId
    exportRevision.value = revision
    exportReady.value = false
    await pollExport(result.jobId, generation, revision)
  } catch (e) {
    if (generation === exportGeneration) exportState.value = e instanceof TypeError ? '导出请求结果未知，请直接重试。' : (e as Error).message
  } finally { exportBusy.value = false }
}
async function pollPreview(jobId: string, generation: number, revision: number) {
  window.clearTimeout(previewTimer)
  if (hasUnsavedEditChanges.value) { previewState.value = '请先保存当前编辑内容。'; return }
  try {
    const response = await apiFetch(`/api/local/jobs/${jobId}`)
    if (!response.ok) throw new Error('无法读取样片任务。')
    const job = await response.json()
    if (generation !== previewGeneration || localProject.value?.revision !== revision || hasUnsavedEditChanges.value) return
    previewJobStatus.value = job.state
    if (job.state === 'SUCCEEDED') {
      if (job.renderVersionCompatible === false) {
        previewReady.value = false; previewState.value = '样片由旧版渲染配置生成，请重新生成。'; return
      }
      const media = await apiFetch(`/api/local/jobs/${jobId}/media`, { headers: { Range: 'bytes=0-0' }, cache: 'no-store' })
      if (generation !== previewGeneration || localProject.value?.revision !== revision || hasUnsavedEditChanges.value) return
      if (!media.ok) { previewState.value = '样片文件无法读取，请重新生成。'; return }
      previewReady.value = true; previewState.value = `第 ${revision} 版样片已就绪。`; return
    }
    if (job.state === 'FAILED' || job.state === 'CANCELLED') {
      previewState.value = job.state === 'FAILED'
        ? (job.result?.code === 'RENDER_VERSION_MISMATCH' ? '渲染器版本不匹配，请重试或重新生成样片。' : '样片生成失败。')
        : '样片任务已取消。'
      return
    }
    previewState.value = job.state === 'RUNNING' ? `正在${taskStage(job.stage, 'preview')}${elapsedSuffix(job)}${attemptSuffix(job)}。` :
      job.stage === 'waiting_retry' ? `样片任务等待自动重试${elapsedSuffix(job)}${attemptSuffix(job)}。` : `样片任务排队中${elapsedSuffix(job)}${attemptSuffix(job)}。`
    previewTimer = window.setTimeout(() => pollPreview(jobId, generation, revision), 2000)
  } catch {
    if (generation === previewGeneration) previewState.value = '样片状态读取失败，请重试。'
  }
}
async function requestPreview() {
  const project = localProject.value
  if (!project || !project.hasCurrentRevision || previewBusy.value || previewCancelBusy.value) return
  if (pendingRetries.has(previewJob.value)) { previewState.value = '上次重试结果未知，请先重试原请求。'; return }
  if (pendingIntent?.projectId === project.id) { previewState.value = '目标更新结果未知，请先重试目标更新。'; return }
  if (hasUnsavedEditChanges.value) { previewState.value = '请先保存当前编辑内容。'; return }
  const body = JSON.stringify({ intentId: project.intentId, revision: project.revision })
  if (pendingPreview && pendingPreview.body !== body) { previewState.value = '上次请求结果未知，请先重试原版本。'; return }
  pendingPreview ??= { key: crypto.randomUUID(), body }
  previewBusy.value = true
  const generation = ++previewGeneration
  window.clearTimeout(previewTimer)
  previewReady.value = false
  try {
    const response = await apiFetch(`/api/local/projects/${project.id}/previews`, { method: 'POST',
      headers: { 'Content-Type': 'application/json', 'Idempotency-Key': pendingPreview.key }, body })
    if (response.status >= 500) throw new Error('样片请求结果未知，请直接重试。')
    const result = await response.json().catch(() => { throw new Error('样片请求结果未知，请直接重试。') })
    if (generation !== previewGeneration) return
    if (!response.ok) {
      pendingPreview = null
      const code = result.detail?.code
      throw new Error(code === 'EXECUTION_NOT_STOPPED' ? '原样片任务尚未确认退出，请稍后重试。' : code === 'UPLOAD_REQUIRED' ? '请先创建绑定上传素材的项目。' :
        code === 'INTENT_CONFLICT' || code === 'REVISION_CONFLICT' ? '项目版本或目标已变化，请重新读取项目。' : '样片任务创建失败，请检查版本和服务配置。')
    }
    if (typeof result.jobId !== 'string' || !/^[0-9a-f]{32}$/.test(result.jobId)) throw new Error('样片请求结果未知，请直接重试。')
    pendingPreview = null
    previewJob.value = result.jobId
    await pollPreview(result.jobId, generation, project.revision)
  } catch (e) {
    if (generation === previewGeneration) previewState.value = e instanceof TypeError ? '请求结果未知，请直接重试。' : (e as Error).message
  } finally { previewBusy.value = false }
}

async function submitRetry(jobId: string, body: string): Promise<string> {
  const existing = pendingRetries.get(jobId)
  if (existing && existing.body !== body) throw new Error('上次重试结果未知，请恢复原样片后重试。')
  const pending = existing ?? { key: crypto.randomUUID(), body }
  pendingRetries.set(jobId, pending)
  const response = await apiFetch(`/api/local/jobs/${encodeURIComponent(jobId)}/retry`, {
    method: 'POST', headers: { 'Content-Type': 'application/json', 'Idempotency-Key': pending.key }, body: pending.body
  })
  if (response.status >= 500) throw new Error('重试结果未知，请再次点击重试。')
  const result = await response.json()
  if (!response.ok) {
    pendingRetries.delete(jobId)
    const code = result.detail?.code
    throw new Error(code === 'EXECUTION_NOT_STOPPED' ? '原任务尚未确认退出，请稍后重试。' :
      code === 'REVISION_CONFLICT' || code === 'INTENT_CONFLICT' ? '项目版本或目标已变化，请重新读取项目。' :
      code === 'PREVIEW_VERSION_MISMATCH' ? '样片由旧版渲染配置生成，请重新生成并确认。' :
      code === 'PREVIEW_MISMATCH' ? '样片已不可用，请重新生成并确认。' :
      code === 'JOB_CONTEXT_CHANGED' ? '素材或模型配置已变化，无法重试原任务。' :
      response.status === 404 ? '任务或关联素材已不可访问。' : '无法重试任务，请刷新状态后检查。')
  }
  if (typeof result.jobId !== 'string' || !/^[a-f0-9]{32}$/.test(result.jobId)) throw new Error('重试结果未知，请再次点击重试。')
  pendingRetries.delete(jobId)
  return result.jobId
}

async function retryMediaJob(kind: 'preview' | 'export') {
  const project = localProject.value
  const jobId = kind === 'preview' ? previewJob.value : exportJob.value
  const status = kind === 'preview' ? previewJobStatus : exportJobStatus
  const busy = kind === 'preview' ? previewBusy : exportBusy
  const state = kind === 'preview' ? previewState : exportState
  if (!project || !project.hasCurrentRevision || !jobId || busy.value || saving.value ||
      !['FAILED', 'CANCELLED'].includes(status.value)) return
  if (hasUnsavedEditChanges.value) { state.value = '请先保存当前编辑并生成样片。'; return }
  if (pendingIntent?.projectId === project.id) { state.value = '目标更新结果未知，请先重试目标更新。'; return }
  if (kind === 'preview' && pendingPreview) { state.value = '样片请求结果未知，请先重试原请求。'; return }
  if (kind === 'export' && pendingExport) { state.value = '导出请求结果未知，请先重试原请求。'; return }
  if (kind === 'export' && (!previewReady.value || !previewJob.value || exportRevision.value !== project.revision)) {
    state.value = '请先生成并确认当前版本的样片。'; return
  }
  if (kind === 'export' && exportPreviewBlocking.value) { state.value = exportPreviewBlocking.value; return }
  if (kind === 'export' && !window.confirm(exportConfirmation(project.revision, project.expiresAt, true))) return
  const body = kind === 'export' ? JSON.stringify({ confirmed: true, previewJobId: previewJob.value }) : '{}'
  busy.value = true
  const generation = kind === 'preview' ? ++previewGeneration : ++exportGeneration
  if (kind === 'preview') window.clearTimeout(previewTimer)
  else window.clearTimeout(exportTimer)
  try {
    const newId = await submitRetry(jobId, body)
    if (localProject.value?.id !== project.id || localProject.value.intentId !== project.intentId ||
        localProject.value.revision !== project.revision || hasUnsavedEditChanges.value ||
        (kind === 'preview' ? generation !== previewGeneration : generation !== exportGeneration)) return
    if (kind === 'preview') {
      previewJob.value = newId; previewReady.value = false
      await pollPreview(newId, generation, project.revision)
    } else {
      exportJob.value = newId; exportReady.value = false; exportRevision.value = project.revision
      await pollExport(newId, generation, project.revision)
    }
  } catch (e) {
    if (kind === 'preview' ? generation === previewGeneration : generation === exportGeneration)
      state.value = e instanceof TypeError ? '重试结果未知，请再次点击重试。' : (e as Error).message
  } finally { busy.value = false }
}

async function cancelMediaJob(kind: 'preview' | 'export') {
  const jobId = kind === 'preview' ? previewJob.value : exportJob.value
  const busy = kind === 'preview' ? previewCancelBusy : exportCancelBusy
  const state = kind === 'preview' ? previewState : exportState
  const status = kind === 'preview' ? previewJobStatus : exportJobStatus
  if (!jobId || busy.value || !['QUEUED', 'RUNNING'].includes(status.value)) return
  busy.value = true
  const generation = kind === 'preview' ? ++previewGeneration : ++exportGeneration
  if (kind === 'preview') window.clearTimeout(previewTimer)
  else window.clearTimeout(exportTimer)
  const isCurrent = () => kind === 'preview'
    ? generation === previewGeneration && previewJob.value === jobId
    : generation === exportGeneration && exportJob.value === jobId
  try {
    const response = await apiFetch(`/api/local/jobs/${jobId}/cancel`, { method: 'POST' })
    if (!isCurrent()) return
    if (response.status === 409) {
      const latestResponse = await apiFetch(`/api/local/jobs/${jobId}`)
      if (!latestResponse.ok) throw new Error('无法读取任务状态。')
      const latest = await latestResponse.json()
      if (!isCurrent()) return
      status.value = latest.state
      if (kind === 'preview' && hasUnsavedEditChanges.value) {
        state.value = '旧样片任务状态已变化；请保存当前编辑并重新生成样片。'
        return
      }
      state.value = '任务状态已变化，正在刷新。'
      if (kind === 'preview' && localProject.value) await pollPreview(jobId, generation, localProject.value.revision)
      if (kind === 'export') await pollExport(jobId, generation, exportRevision.value)
      return
    }
    if (!response.ok) throw new Error('取消请求失败。')
    status.value = 'CANCELLED'
    state.value = `${kind === 'preview' ? '样片' : '导出'}任务已取消，正在运行的处理可能仍需时间退出。`
  } catch {
    if (isCurrent()) state.value = '取消结果未知，请刷新状态或重试取消。'
  } finally { busy.value = false }
}
async function pollAnalysis(jobId: string, generation: number, inputSnapshot: number, recovered = false) {
  window.clearTimeout(analysisTimer)
  try {
    const response = await apiFetch(`/api/local/jobs/${jobId}`)
    if (!response.ok) throw new Error('任务状态读取失败。')
    const job = await response.json()
    if (generation !== analysisGeneration) return
    if (job.kind !== 'analyze') { analysisJobStatus.value = ''; analysisState.value = '该编号不是分析任务。'; return }
    analysisJobStatus.value = job.state
    if (job.state === 'SUCCEEDED') {
      if (recovered || inputSnapshot !== inputVersion || analysisEditSnapshot !== editVersion) {
        recoveringJob = true
        const context = job.context
        if (!context || !/^[0-9a-f]{32}$/.test(context.uploadId || '') || typeof context.topic !== 'string' ||
            ![30, 45, 60].includes(context.targetSec) || typeof context.requiredKeyword !== 'string') {
          analysisState.value = '该旧任务缺少素材或目标信息，请重新提交分析。'
          return
        }
        if (!validAnalysisResult(job.result)) {
          analysisState.value = '任务结果格式不完整，无法载入，请重新提交分析。'
          return
        }
        recoveredAnalysis.value = { ...job.result, context }
        analysisWarning.value = repeatedTranscriptWarning(job.result.warnings)
        analysisState.value = `任务已完成，主题：${context.topic}。载入将替换当前目标、素材和编辑内容。`
        return
      }
      if (!validAnalysisResult(job.result)) {
        analysisState.value = '任务结果格式不完整，无法载入，请重新提交分析。'
        return
      }
      const sentences: Sentence[] = job.result.transcript.sentences
      transcript.value = sentences.map(s => `${s.startMs / 1000}-${s.endMs / 1000} ${s.text}`).join('\n')
      submittedSentences.value = sentences
      candidates.value = job.result.candidates
      diagnostics.value = job.result.diagnostics ?? null
      rankingMessage.value = rankingLabel(job.result.ranking)
      recoveredAnalysis.value = null
      analysisWarning.value = repeatedTranscriptWarning(job.result.warnings)
      rememberAnalysis(jobId)
      analysisInputSnapshot = inputVersion
      analysisState.value = '分析完成，请检查原文和候选。'
      return
    }
    if (job.state === 'FAILED' || job.state === 'CANCELLED') { analysisState.value = job.state === 'FAILED' ? (job.result?.code === 'NO_SPEECH' ? '未检测到可识别的语音，请检查音轨或更换素材。' : `${taskStage(job.result?.stage, 'analyze')}失败，请检查素材和模型配置后重试。`) : '任务已取消。'; return }
    analysisState.value = job.state === 'RUNNING' ? `正在${taskStage(job.stage, 'analyze')}${elapsedSuffix(job)}${attemptSuffix(job)}。` :
      job.stage === 'waiting_retry' ? `分析任务等待自动重试${elapsedSuffix(job)}${attemptSuffix(job)}。` : `任务排队中${elapsedSuffix(job)}${attemptSuffix(job)}。`
    analysisTimer = window.setTimeout(() => pollAnalysis(jobId, generation, inputSnapshot, recovered), 2000)
  } catch {
    if (generation === analysisGeneration) analysisState.value = '任务状态暂时不可用，请点击刷新状态。'
  }
}
let recoveringJob = false
function restoreAnalysis() {
  const id = restoreJobId.value.trim()
  if (!/^[0-9a-f]{32}$/.test(id)) { analysisState.value = '请输入有效的任务编号。'; return }
  analysisGeneration++
  window.clearTimeout(analysisTimer)
  analysisJob.value = id
  rememberAnalysis(id)
  recoveringJob = true
  recoveredAnalysis.value = null
  analysisWarning.value = ''
  analysisInputSnapshot = inputVersion
  pollAnalysis(id, analysisGeneration, analysisInputSnapshot, true)
}
function applyRecoveredAnalysis() {
  if (analysisBusy.value || saving.value || uploadBusy.value || previewBusy.value || exportBusy.value || previewCancelBusy.value || exportCancelBusy.value) return
  if (pendingAnalysis) { analysisState.value = '上次分析提交结果未知，请先重试原请求。'; return }
  if (!recoveredAnalysis.value) return
  const result = recoveredAnalysis.value
  if (!validAnalysisResult(result)) {
    recoveredAnalysis.value = null
    analysisWarning.value = ''
    analysisState.value = '任务结果格式不完整，无法载入，请重新提交分析。'
    return
  }
  const warning = uncertainRequestWarning()
  if ((localProject.value || firstId.value || transcript.value.trim() || topic.value.trim() || keyword.value.trim() || selectedFile.value || warning) &&
      !window.confirm(`载入分析结果会替换当前目标、转写和片段编辑。${localProject.value ? '已保存的项目不会改变。' : ''}${warning}\n\n继续吗？`)) return
  discardPendingRequests()
  inputVersion++
  localProject.value = null
  editingIntent.value = false
  firstId.value = ''; lastId.value = ''; captionEdits.value = {}
  validation.value = ''; validationError.value = ''; saveMessage.value = ''
  savedEditVersion = -1
  previewGeneration++; exportGeneration++
  window.clearTimeout(previewTimer); window.clearTimeout(exportTimer)
  previewJob.value = ''; previewReady.value = false; previewState.value = ''
  exportJob.value = ''; exportReady.value = false; exportState.value = ''
  topic.value = result.context.topic
  keyword.value = result.context.requiredKeyword
  duration.value = result.context.targetSec
  uploadedId.value = result.context.uploadId
  selectedFile.value = null
  if (videoFileInput.value) videoFileInput.value.value = ''
  if (mediaUrl.value) URL.revokeObjectURL(mediaUrl.value)
  mediaUrl.value = ''
  uploadMessage.value = '已关联分析任务的素材，可回听原声并继续创建项目。更换视频会清除当前分析。'
  transcript.value = result.transcript.sentences.map(s => `${s.startMs / 1000}-${s.endMs / 1000} ${s.text}`).join('\n')
  submittedSentences.value = result.transcript.sentences
  candidates.value = result.candidates
  diagnostics.value = result.diagnostics ?? null
  rankingMessage.value = rankingLabel(result.ranking)
  rememberAnalysis(analysisJob.value)
  recoveredAnalysis.value = null
  analysisWarning.value = repeatedTranscriptWarning(result.warnings)
  analysisInputSnapshot = inputVersion
  analysisState.value = '已载入任务结果，请检查原文和候选。'
}
async function startAnalysis() {
  if (saving.value) return
  if (pendingRetries.has(analysisJob.value)) { analysisState.value = '上次重试结果未知，请先重试原请求。'; return }
  if (!uploadedId.value || analysisBusy.value || !topic.value.trim()) { analysisState.value = '请先上传素材并填写主题。'; return }
  const body = JSON.stringify({ uploadId: uploadedId.value, topic: topic.value, targetSec: duration.value, requiredKeyword: keyword.value, useLocalModel: useLocalModel.value })
  if (pendingAnalysis && pendingAnalysis.body !== body) { analysisState.value = '上次提交结果未知，请恢复原目标后重试。'; return }
  pendingAnalysis ??= { key: crypto.randomUUID(), body }
  analysisBusy.value = true
  analysisWarning.value = ''
  const shouldRecover = !!(localProject.value || firstId.value || transcript.value.trim())
  const generation = ++analysisGeneration
  const inputSnapshot = inputVersion
  const editSnapshot = editVersion
  window.clearTimeout(analysisTimer)
  try {
    const response = await apiFetch('/api/local/analyses', { method: 'POST', headers: { 'Content-Type': 'application/json', 'Idempotency-Key': pendingAnalysis.key }, body })
    if (response.status >= 500) throw new Error('提交结果未知，请直接重试当前目标；如持续失败，请检查本地模型和任务服务。')
    if (!response.ok) { pendingAnalysis = null; throw new Error('无法提交分析任务，请检查目标和素材。') }
    const result = await response.json().catch(() => { throw new Error('提交结果未知，请直接重试当前目标。') })
    if (generation !== analysisGeneration) return
    if (typeof result.jobId !== 'string' || !/^[0-9a-f]{32}$/.test(result.jobId)) throw new Error('提交结果未知，请直接重试当前目标。')
    pendingAnalysis = null
    recoveredAnalysis.value = null
    analysisJob.value = result.jobId
    if (inputSnapshot === inputVersion) rememberAnalysis(result.jobId)
    recoveringJob = shouldRecover
    restoreJobId.value = result.jobId
    analysisInputSnapshot = inputSnapshot
    analysisEditSnapshot = editSnapshot
    await pollAnalysis(result.jobId, generation, inputSnapshot, shouldRecover)
  } catch (e) {
    if (generation === analysisGeneration) analysisState.value = e instanceof TypeError ? '提交结果未知，请直接重试当前目标。' : (e as Error).message
  } finally { analysisBusy.value = false }
}
async function retryAnalysis() {
  const jobId = analysisJob.value
  if (!jobId || analysisBusy.value || saving.value || !['FAILED', 'CANCELLED'].includes(analysisJobStatus.value)) return
  if (pendingAnalysis) { analysisState.value = '上次提交结果未知，请先重试原请求。'; return }
  analysisBusy.value = true
  const generation = ++analysisGeneration
  window.clearTimeout(analysisTimer)
  try {
    const newId = await submitRetry(jobId, '{}')
    if (generation !== analysisGeneration || analysisJob.value !== jobId) return
    analysisJob.value = newId
    restoreJobId.value = newId
    recoveredAnalysis.value = null
    recoveringJob = true
    analysisInputSnapshot = inputVersion
    rememberAnalysis(newId)
    await pollAnalysis(newId, generation, analysisInputSnapshot, true)
  } catch (e) {
    if (generation === analysisGeneration) analysisState.value = e instanceof TypeError ? '重试结果未知，请再次点击重试。' : (e as Error).message
  } finally { analysisBusy.value = false }
}

async function cancelAnalysis() {
  if (!analysisJob.value) return
  const generation = analysisGeneration
  const response = await apiFetch(`/api/local/jobs/${analysisJob.value}/cancel`, { method: 'POST' }).catch(() => null)
  if (generation !== analysisGeneration) return
  if (!response?.ok) { analysisState.value = '取消失败，请刷新状态。'; return }
  analysisGeneration++
  window.clearTimeout(analysisTimer)
  analysisJobStatus.value = 'CANCELLED'
  analysisState.value = '任务已取消，正在运行的处理可能仍需时间退出。'
}
function showContext(candidate: Candidate): Sentence[] {
  const all = submittedSentences.value
  const start = all.findIndex(s => s.id === candidate.firstSentenceId)
  const end = all.findIndex(s => s.id === candidate.lastSentenceId)
  return start < 0 || end < start ? [] : all.slice(Math.max(0, start - 1), Math.min(all.length, end + 2))
}
function evidenceLabel(candidate: Candidate, sentenceId: string): string {
  const labels: string[] = []
  if (Array.isArray(candidate.topicEvidenceSentenceIds) && candidate.topicEvidenceSentenceIds.includes(sentenceId)) {
    labels.push(candidate.topicMatch === 'exact' ? '主题命中' : '主题线索')
  }
  if (Array.isArray(candidate.keywordEvidenceSentenceIds) && candidate.keywordEvidenceSentenceIds.includes(sentenceId)) {
    labels.push('必含原话')
  }
  if (labels.length) return labels.join(' · ')
  return Array.isArray(candidate.evidenceSentenceIds) && candidate.evidenceSentenceIds.includes(sentenceId) ? '依据' : ''
}
function seek(ms: number) {
  if (!video.value) return
  contextPlaybackGeneration++
  candidateQueueActive.value = false
  candidatePlayingKey.value = ''
  contextPlaybackEnd.value = null
  try {
    video.value.currentTime = ms / 1000
    video.value.focus()
    contextPlaybackMessage.value = '已定位原片，请使用播放器回听。'
  } catch {
    contextPlaybackMessage.value = '暂时无法定位，请等待原片加载后重试。'
  }
}
function playContext(candidate: Candidate) {
  const player = video.value
  const context = showContext(candidate)
  if (!player || !context.length) return
  candidateQueueActive.value = false
  candidatePlayingKey.value = ''
  const start = context[0]!.startMs / 1000
  const end = context[context.length - 1]!.endMs / 1000
  const generation = ++contextPlaybackGeneration
  try {
    player.currentTime = start
    contextPlaybackEnd.value = end
    contextPlaybackMessage.value = `正在回听原片 ${clock(start * 1000)} — ${clock(end * 1000)}。`
    player.focus()
    void player.play().catch(() => {
      if (generation !== contextPlaybackGeneration) return
      contextPlaybackMessage.value = '无法自动播放，请在原片播放器中点击播放；到达上下文结尾后会暂停。'
    })
  } catch {
    contextPlaybackEnd.value = null
    contextPlaybackMessage.value = '暂时无法定位，请等待原片加载后重试。'
  }
}
function stopContextAtEnd() {
  if (video.value && contextPlaybackEnd.value !== null && video.value.currentTime >= contextPlaybackEnd.value) {
    video.value.pause()
    contextPlaybackEnd.value = null
    if (advanceCandidateQueue()) return
    candidatePlayingKey.value = ''
    contextPlaybackMessage.value = '已播放完这段上下文。'
  }
}
function onSourceEnded() {
  if (contextPlaybackEnd.value !== null) {
    contextPlaybackEnd.value = null
    if (advanceCandidateQueue()) return
    candidatePlayingKey.value = ''
    contextPlaybackMessage.value = '原片已播放结束，请核对转写时间。'
  }
}

function parseTranscript(value: string): Sentence[] {
  return value.split(/\r?\n/).filter(line => line.trim()).map((line, index) => {
    const match = line.match(/^\s*(\d+(?:\.\d+)?)\s*-\s*(\d+(?:\.\d+)?)\s+(.+?)\s*$/)
    if (!match) throw new Error(`第 ${index + 1} 行格式有误，请使用“起始秒-结束秒 原文”。`)
    return { id: `s${index + 1}`, startMs: Math.round(Number(match[1]) * 1000), endMs: Math.round(Number(match[2]) * 1000), text: match[3]! }
  })
}

function clock(ms: number) {
  const seconds = Math.floor(ms / 1000)
  return `${String(Math.floor(seconds / 60)).padStart(2, '0')}:${String(seconds % 60).padStart(2, '0')}`
}

function secondsText(ms: number) {
  return (ms / 1000).toFixed(3).replace(/\.?0+$/, '')
}

function preciseClock(ms: number) {
  const remainder = ms % 1000
  return clock(ms) + (remainder ? `.${String(remainder).padStart(3, '0')}` : '')
}

async function submit() {
  if (busy.value) return
  if (firstId.value && !window.confirm(`重新查找会替换当前片段和字幕编辑。${localProject.value ? '已保存的版本不会改变。' : ''}继续吗？`)) return
  error.value = ''
  searchStatus.value = ''
  const requestVersion = inputVersion
  const editSnapshot = editVersion
  try {
    const sentences = parseTranscript(transcript.value)
    if (!topic.value.trim() || !sentences.length) throw new Error('请填写主题并至少输入一句转写。')
    busy.value = true
    searchStatus.value = '正在查找候选片段。'
    const response = await apiFetch('/api/local/plan', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ topic: topic.value, targetSec: duration.value, requiredKeyword: keyword.value, sentences, useLocalModel: useLocalModel.value }) })
    if (!response.ok) throw new Error(response.status === 422 ? '请检查时间顺序、句子范围和目标时长。' : '服务暂时不可用，请稍后重试。')
    const result = await response.json()
    if (requestVersion !== inputVersion || editSnapshot !== editVersion) {
      searchStatus.value = ''
      error.value = '页面内容已变化，请确认后重新查找。'
      return
    }
    if (!result || !Array.isArray(result.candidates)) throw new Error('候选结果格式不完整，请稍后重试。')
    firstId.value = ''
    submittedSentences.value = sentences
    candidates.value = result.candidates
    clearCandidateCompare()
    diagnostics.value = result.diagnostics ?? null
    rankingMessage.value = rankingLabel(result.ranking)
    searchStatus.value = result.candidates.length ? `找到 ${result.candidates.length} 个候选片段。` : '暂未找到候选片段，可以调整条件或从原文手选。'
  } catch (e) {
    searchStatus.value = ''
    if (requestVersion === inputVersion) error.value = e instanceof TypeError ? '无法连接本地服务，请确认 API 已启动。' : (e as Error).message
  } finally { busy.value = false }
}
</script>

<template>
  <section id="resume-guard" class="card resume-guard" aria-labelledby="resume-title">
    <h2 id="resume-title" ref="resumeHeading" tabindex="-1">正在恢复页面</h2>
    <p v-if="resumeMessage" class="warning" role="alert">{{ resumeMessage }}</p>
    <p v-else class="hint" role="status">正在确认会话与项目状态，未保存的输入暂留在此页面。</p>
    <button v-if="resumeMessage" id="resume-retry" ref="resumeRetryButton" type="button" class="primary" :disabled="resumeChecking" @click="resumeCachedWorkspace">{{ resumeChecking ? '正在核验…' : '重试核验' }}</button>
  </section>
  <main class="shell">
    <header class="header"><span class="mark">剪</span><div><strong>剪序</strong><span class="sub">自动剪辑工作台</span></div><span class="badge">本地预览</span><button v-if="sessionReady && authRequired && authenticated" type="button" class="secondary logout" :disabled="authBusy" @click="logout">退出登录</button></header>
    <p v-if="authRequired && authenticated && authMessage" class="error" role="alert">{{ authMessage }}</p>
    <section v-if="!sessionReady" class="card login" aria-labelledby="session-title">
      <h2 id="session-title">检查会话状态</h2>
      <p v-if="sessionMessage" class="error" role="alert">{{ sessionMessage }}</p>
      <p v-else class="hint" role="status">正在连接本地服务…</p>
      <button v-if="sessionMessage" type="button" class="primary" :disabled="sessionChecking" @click="initializeSession">{{ sessionChecking ? '正在检查…' : '重试' }}</button>
    </section>
    <section v-else-if="authRequired && !authenticated" class="card login" aria-labelledby="login-title">
      <h2 id="login-title">使用邀请码登录</h2>
      <p class="hint">当前服务已启用账号会话。请输入管理员发放的一次性邀请码；邀请码只用于本次兑换，不会保存在浏览器中。登录或其他标签页切换账号会清除本页面未保存的内容，已保存项目可从列表读取。</p>
      <form @submit.prevent="submitInvitation">
        <label for="invitation">邀请码</label>
        <input id="invitation" v-model="invitation" type="password" autocomplete="off" maxlength="200" placeholder="粘贴邀请码">
        <p v-if="authMessage" class="error" role="alert">{{ authMessage }}</p>
        <button class="primary" :disabled="authBusy">{{ authBusy ? '正在验证…' : '登录' }}</button>
      </form>
    </section>
    <template v-else>
    <section class="intro"><p class="eyebrow">从一句话开始</p><h1>找到值得留下的片段</h1><p>告诉剪序你想讲什么，再用原文核对每一个候选。</p></section>
    <section v-if="projectRequestRecovery.length || projectRequestStorageWarning" class="card" aria-labelledby="request-recovery-title">
      <h2 id="request-recovery-title">项目操作结果核对</h2>
      <p class="hint">仅在本标签页保存请求标识，不保存转写或字幕。查不到不代表操作未提交；请稍后重查或查看项目列表。</p>
      <p v-if="projectRequestStorageWarning" class="warning" role="status">{{ projectRequestStorageWarning }}</p>
      <ul v-if="projectRequestRecovery.length">
        <li v-for="entry in projectRequestRecovery" :key="recoveryEntryId(entry)">
          <strong>{{ projectRequestLabels[entry.kind] }}</strong>
          <span v-if="entry.projectId" class="hint"> · 项目 {{ entry.projectId }}</span>
          <button type="button" class="secondary" :disabled="!!projectRequestChecking" @click="checkProjectRequest(entry)">{{ projectRequestChecking === recoveryEntryId(entry) ? '查询中…' : '核对结果' }}</button>
          <button type="button" class="secondary" :disabled="!!projectRequestChecking" @click="dismissProjectRequest(entry)">移除线索</button>
          <p v-if="projectRequestResults[recoveryEntryId(entry)]" class="hint" role="status">{{ projectRequestResults[recoveryEntryId(entry)]?.message }}</p>
          <button v-if="projectRequestResults[recoveryEntryId(entry)]?.projectId" type="button" class="secondary" :disabled="saving || uploadBusy || analysisBusy" @click="openRecoveredProject(entry)">读取当前项目</button>
        </li>
      </ul>
    </section>
    <section class="card restore">
      <details>
        <summary>本地项目（{{ projects.length }}{{ projectsMore ? '+' : '' }}）</summary>
        <p class="hint">新项目创建 7 天后撤销访问并进入清理；执行器需保持运行，历史残留仍需核验。旧项目不会自动启用此策略。</p>
        <p v-if="projectsMessage" class="warning" role="status">{{ projectsMessage }}</p>
        <p v-else-if="!projects.length && !projectsLoading" class="hint">还没有保存的项目。</p>
        <ul v-if="projects.length" class="project-list">
          <li v-for="project in projects" :key="project.id">
            <div><strong>{{ project.topic || '未命名项目' }}</strong><p class="hint">第 {{ project.revision }} 版 · {{ updatedLabel(project.updatedAt) }}</p><p class="hint">{{ expiryLabel(project.expiresAt) }}</p></div>
            <div class="project-actions"><button type="button" class="secondary" :disabled="saving || uploadBusy || analysisBusy || deleteBusy || previewBusy || exportBusy || previewCancelBusy || exportCancelBusy" @click="openProject(project.id)">打开</button>
              <button type="button" class="secondary danger" :disabled="saving || uploadBusy || analysisBusy || deleteBusy || projectsLoading" :aria-label="`清理项目 ${project.topic || project.id}`" @click="deleteTarget = project; deletionMessage = ''">清理</button></div>
          </li>
        </ul>
        <div v-if="deleteTarget" class="deletion-confirm" role="group" aria-labelledby="delete-title">
          <strong id="delete-title">确认清理“{{ deleteTarget.topic || '未命名项目' }}”？</strong>
          <p class="hint">确认后立即撤销访问；执行器会停止相关任务并清理已知数据。共享原片在其他活动项目使用时保留。旧版临时文件、日志和备份仍待核验，不能保证完全清除；已下载副本不会受影响。</p>
          <button type="button" class="secondary danger" :disabled="deleteBusy" @click="confirmDeletion">{{ deleteBusy ? '提交中…' : '确认撤销访问并清理' }}</button>
          <button type="button" class="secondary" :disabled="deleteBusy" @click="deleteTarget = null">取消</button>
        </div>
        <button type="button" class="secondary" :disabled="projectsLoading || deleteBusy" @click="loadProjects()">刷新列表</button>
        <button v-if="projectsMore" type="button" class="secondary" :disabled="projectsLoading || deleteBusy" @click="loadProjects(true)">加载更多</button>
      </details>
      <details>
        <summary>清理状态（{{ deletions.length }}{{ deletionsMore ? '+' : '' }}）</summary>
        <p class="hint">执行器需保持运行。只显示最近 20 条记录，不代表完全删除。</p>
        <ul v-if="deletions.length" class="deletion-list"><li v-for="item in deletions" :key="item.id"><span>项目 {{ item.id }}</span><strong>{{ item.blocker === 'UNCONFIRMED_EXECUTION' ? '等待任务退出确认；持续等待请联系本机管理员' : item.blocker === 'DIAGNOSTICS_UNAVAILABLE' ? '清理状态暂不可检查；请联系本机管理员' : item.blocker === 'CONSISTENCY_REVIEW' ? '素材引用状态需核验；请联系本机管理员' : item.state === 'CLEANING' ? '清理中' : '已处理已知数据，残留待核验' }}</strong><span v-if="item.lastAttempt" class="hint">上次尝试（{{ new Date(item.lastAttempt.observedAt * 1000).toLocaleString() }}）：{{ cleanupAttemptMessage[item.lastAttempt.reason] || '状态待核验' }}；持续受阻请联系本机管理员。此记录可能已过时。</span></li></ul>
        <p v-else-if="!deletionsLoading" class="hint">暂无清理记录。</p>
        <button type="button" class="secondary" :disabled="deletionsLoading" @click="loadDeletions()">刷新清理状态</button>
      </details>
      <p v-if="deletionMessage" class="warning" role="status">{{ deletionMessage }}</p>
      <label for="restore-id">按编号恢复项目</label><div class="row"><input id="restore-id" v-model="restoreId" placeholder="输入本地项目编号"><button type="button" class="secondary" :disabled="saving || uploadBusy || analysisBusy || deleteBusy || previewBusy || exportBusy || previewCancelBusy || exportCancelBusy" @click="openProject(restoreId)">读取项目</button></div><p v-if="restoreMessage" role="status" class="hint">{{ restoreMessage }}</p>
    </section>
    <div class="layout"><section class="card"><div class="section-head"><div><span class="step">01</span><h2>描述你的目标</h2></div><p>支持带时间码的逐句转写</p></div>
      <label for="video-file">选择视频 <small>选填</small></label>
      <input id="video-file" ref="videoFileInput" type="file" accept="video/mp4,video/quicktime" :disabled="uploadBusy || saving || analysisBusy || previewBusy || exportBusy || previewCancelBusy || exportCancelBusy" @change="selectVideo">
      <p v-if="selectedFile" class="hint file-info">当前选择：{{ selectedFile.name }} · {{ selectedSize }}<template v-if="selectedDuration !== null"> · {{ clock(selectedDuration * 1000) }}</template></p>
      <p v-if="selectedSizeError" class="error" role="status">{{ selectedSizeError }}</p>
      <p class="hint">支持 MP4/MOV、H.264/AAC、1–20 分钟、最大 1 GiB。也可在电脑上传，稍后在手机审片。同账号多个标签页上传同一文件时可能共用进度；放弃该上传会影响其他标签页。</p>
      <video v-if="sourceUrl" ref="video" class="player" :src="sourceUrl" controls playsinline preload="metadata" aria-label="原片播放器" @error="sourcePlaybackError" @loadedmetadata="sourceMetadata" @timeupdate="stopContextAtEnd" @ended="onSourceEnded"></video>
      <p v-if="sourceError" class="warning" role="status">{{ sourceError }}</p><p v-if="contextPlaybackMessage" class="hint" role="status">{{ contextPlaybackMessage }}</p>
      <label v-if="selectedFile" class="consent"><input v-model="uploadAuthorized" type="checkbox" :disabled="uploadBusy">我有权上传并处理此视频</label>
      <button v-if="selectedFile" type="button" class="secondary upload-button" :disabled="uploadBusy || !!selectedSizeError" @click="uploadVideo">{{ uploadBusy ? '处理中…' : '上传素材到本地服务' }}</button>
      <progress v-if="uploadBusy" :value="uploadProgress" max="100" aria-label="上传进度"></progress><p v-if="uploadMessage" class="hint" role="status">{{ uploadMessage }}</p><p v-if="uploadStorageWarning" class="warning" role="status">{{ uploadStorageWarning }}</p>
      <div v-if="uploadTranscode" class="transcode-guide"><p class="hint">{{ uploadTranscode.hint }}</p><div class="row"><label class="consent"><input v-model="transcodeShell" type="radio" value="bash">macOS / Linux 终端</label><label class="consent"><input v-model="transcodeShell" type="radio" value="powershell">Windows PowerShell</label></div><textarea ref="transcodeBox" :value="transcodeCommandText" readonly rows="5" aria-label="FFmpeg 一键转码命令" @focus="selectTranscodeText"></textarea><p><button type="button" class="secondary" @click="copyTranscodeCommand">复制转码命令</button> <span v-if="transcodeCopyState" class="hint" role="status">{{ transcodeCopyState }}</span></p></div>
      <form @submit.prevent="submit"><label for="topic">短片主题</label><input id="topic" v-model="topic" :readonly="!!localProject" maxlength="200" placeholder="例如：窗边布光" required>
      <div class="row"><div><label for="duration">目标时长</label><select id="duration" v-model.number="duration" :disabled="!!localProject"><option :value="30">约 30 秒</option><option :value="45">约 45 秒</option><option :value="60">约 60 秒</option></select></div><div><label for="keyword">必须保留的原话 <small>选填</small></label><input id="keyword" v-model="keyword" :readonly="!!localProject" maxlength="200" placeholder="例如：阴天"></div></div>
      <label v-if="rerankConfigured" class="consent"><input v-model="useLocalModel" type="checkbox" :disabled="busy || analysisBusy || saving">允许本机模型服务重排候选</label><p v-if="rerankConfigured" class="hint">启用后会向本机模型服务发送候选原文及上下文；请先确认该服务没有转发到外部。后台执行器也须配置同一模型。</p>
      <button v-if="localProject && !editingIntent" type="button" class="secondary" :disabled="saving || uploadBusy || analysisBusy" @click="beginIntentEdit">更改项目目标</button><div v-if="localProject && editingIntent" class="intent-editor"><p class="hint">更新后可复用原片与转写，需要重新选择片段并保存。</p><label for="intent-topic">新主题</label><input id="intent-topic" v-model="intentTopic" :disabled="saving" maxlength="200"><div class="row"><div><label for="intent-duration">新目标时长</label><select id="intent-duration" v-model.number="intentDuration" :disabled="saving"><option :value="30">约 30 秒</option><option :value="45">约 45 秒</option><option :value="60">约 60 秒</option></select></div><div><label for="intent-keyword">新必含原话</label><input id="intent-keyword" v-model="intentKeyword" :disabled="saving" maxlength="200"></div></div><p v-if="intentMessage" class="warning" role="status">{{ intentMessage }}</p><button type="button" class="secondary" :disabled="saving || uploadBusy || analysisBusy" @click="updateProjectIntent">确认更新目标</button> <button type="button" class="secondary" :disabled="saving" @click="closeIntentEdit">收起</button></div>
      <button v-if="uploadedId" type="button" class="secondary" :disabled="analysisBusy || saving" @click="startAnalysis">自动转写并找片段</button><label for="job-id">恢复分析任务 <small>输入任务编号</small></label><div class="row"><input id="job-id" v-model="restoreJobId" placeholder="任务编号"><button type="button" class="secondary" @click="restoreAnalysis">读取任务</button></div><p v-if="analysisJob" class="hint">任务编号 {{ analysisJob }} · 请保留编号以便恢复</p><p v-if="analysisState" class="hint" role="status">{{ analysisState }}</p><div v-if="analysisJob"><button type="button" class="secondary" @click="pollAnalysis(analysisJob, analysisGeneration, analysisInputSnapshot, recoveringJob)">刷新任务状态</button> <button v-if="['QUEUED', 'RUNNING'].includes(analysisJobStatus)" type="button" class="secondary" :disabled="analysisBusy" @click="cancelAnalysis">取消任务</button> <button v-if="['FAILED', 'CANCELLED'].includes(analysisJobStatus)" type="button" class="secondary" :disabled="analysisBusy || saving" @click="retryAnalysis">{{ analysisBusy ? '提交中…' : '重试分析' }}</button> <button v-if="recoveredAnalysis" type="button" class="secondary" :disabled="analysisBusy || saving || uploadBusy || previewBusy || exportBusy || previewCancelBusy || exportCancelBusy" @click="applyRecoveredAnalysis">载入任务结果</button></div>
      <p v-if="analysisWarning" class="warning" role="status">{{ analysisWarning }}</p><label for="transcript">逐句转写</label><p class="hint">每行一句，时间单位为秒。例如 0-15 阴天的窗边布光很柔和。</p><p v-if="hasUnsavedIntent()" class="hint">请先提交或放弃目标修改，再修改转写。</p><textarea id="transcript" v-model="transcript" :readonly="hasUnsavedIntent()" rows="8" placeholder="0-15 阴天的窗边布光很柔和。&#10;15.5-30 让侧光照进来。&#10;30.5-45 最后检查鼻影。" required></textarea>
      <p v-if="error" class="error" role="alert">{{ error }}</p><button class="primary" :disabled="busy">{{ busy ? '正在查找…' : '查找候选片段' }} <span aria-hidden="true">↗</span></button></form>
    </section><section class="card result"><div class="section-head"><div><span class="step">02</span><h2>候选片段</h2></div><p>基于原文生成，建议回听上下文</p></div><p class="hint" role="status" aria-atomic="true">{{ searchStatus }}</p><p v-if="rankingMessage" class="hint" role="status">{{ rankingMessage }}</p>
      <div v-if="candidates === null" class="empty"><span class="empty-icon">✦</span><h3>片段会出现在这里</h3><p>填写主题和逐句转写后，剪序会给出可核对的原文位置。</p></div>
      <div v-else-if="!candidates.length" class="empty"><span class="empty-icon">⌕</span><h3>暂未找到合适片段</h3><p v-if="diagnostics?.code === 'KEYWORD_NOT_FOUND'">转写中没有准确找到必含原话，请回听并核对。手选时仍会按原文严格校验。</p><p v-else-if="diagnostics?.code === 'TOPIC_NOT_FOUND'">转写中没有找到足够的主题线索，请检查主题或原文后重试。</p><p v-else>没有找到符合条件的连续片段，可以调整条件或手选句子。</p><div v-if="diagnostics?.suggestions?.length" class="similar-cues"><p>以下是有一处字符差异的原文线索，仅供回听，不代表必含词已命中。</p><ul class="context"><li v-for="item in diagnostics.suggestions" :key="item.sentenceId"><button type="button" class="time-link" :aria-label="`定位原片 ${clock(item.startMs)}`" :disabled="!sourceUrl || !!sourceError" @click="seek(item.startMs)">{{ clock(item.startMs) }}</button><span>{{ item.text }}</span></li></ul><p v-if="!sourceUrl" class="hint">关联原片后可点击时间回听。</p></div><p v-if="diagnostics?.scanTruncated" class="hint">仅检查了部分转写，请继续人工核对。</p></div>
      <div v-else class="candidate-list"><p v-if="sourceUrl" class="hint">回听在上下文结尾附近暂停，精确切点以保存的时间为准。可点“加入对比”并排查看最多 3 个候选。</p><article v-for="(item, index) in candidates" :key="`${item.inMs}-${item.outMs}`" class="candidate" :data-compared="candidateIsCompared(item) ? 'true' : 'false'"><div class="candidate-top"><span>候选 {{ index + 1 }}</span><strong>{{ clock(item.inMs) }} — {{ clock(item.outMs) }}</strong></div><p>{{ item.reason }}</p><p class="evidence">原文与前后语境</p><ul class="context"><li v-for="sentence in showContext(item)" :key="sentence.id" :class="{ outside: sentence.startMs < item.inMs || sentence.endMs > item.outMs }"><button type="button" class="time-link" :aria-label="`定位原片 ${clock(sentence.startMs)}`" :disabled="!sourceUrl || !!sourceError" @click="seek(sentence.startMs)">{{ clock(sentence.startMs) }}</button><span>{{ sentence.text }}</span><small v-if="evidenceLabel(item, sentence.id)">{{ evidenceLabel(item, sentence.id) }}</small></li></ul><p v-if="!sourceUrl" class="hint">选择本地视频后，点击时间可定位原声。</p><p v-for="warning in item.warnings" :key="warning" class="warning">{{ warning }}</p><div class="candidate-actions"><button type="button" class="secondary" :disabled="!sourceUrl || !!sourceError" @click="playContext(item)">回听前后文</button> <button type="button" class="secondary" :class="{ 'compare-added': candidateIsCompared(item) }" :aria-pressed="candidateIsCompared(item)" @click="toggleCandidateCompare(item)">{{ candidateIsCompared(item) ? '移出对比' : '加入对比' }}</button> <button type="button" class="secondary" @click="choose(item)">审阅这段</button></div></article></div>
      <div v-if="candidateCompare.length" class="candidate-compare" aria-labelledby="candidate-compare-title">
        <div class="candidate-compare-head"><h3 id="candidate-compare-title">候选对比（{{ candidateCompare.length }}/3）</h3><button type="button" class="secondary" @click="clearCandidateCompare()">清空对比</button></div>
        <p class="hint">对比只读取候选原文与切点，不改动当前选段。单播放器顺序连播按“切点内音频”依次播放，避免多路声音互相干扰。</p>
        <p v-if="candidateCompareMessage" class="warning" role="status">{{ candidateCompareMessage }}</p>
        <div class="candidate-compare-play"><button type="button" class="secondary" :disabled="!sourceUrl || !!sourceError || candidateCompare.length < 2" @click="candidateQueueActive ? stopCandidatePlayback('已停止对比连播。') : playCandidateQueue()">{{ candidateQueueActive ? '停止对比连播' : '按顺序连播对比' }}</button><button v-if="candidatePlayingKey" type="button" class="secondary" @click="stopCandidatePlayback('已停止回听。')">停止当前回听</button></div>
        <p v-if="candidateCompare.length < 2" class="hint">再加入至少 1 个候选即可顺序连播；也可对每个候选单独点“单独回听此候选”。</p>
        <p v-if="candidateQueueDone" class="success" role="status">已完成全部候选的顺序连播。</p>
        <div class="candidate-compare-grid"><article v-for="(item, index) in candidateCompare" :key="'cmp-'+candidateKey(item)" class="candidate-compare-card" :data-playing="candidatePlayingKey === candidateKey(item) ? 'true' : 'false'">
          <div class="candidate-top"><strong>{{ candidateLabel(item) }} · 对比第 {{ index + 1 }} 项</strong><span class="hint"># {{ item.firstSentenceId }}–{{ item.lastSentenceId }}</span></div>
          <ul class="candidate-facts"><li>原片范围：{{ clock(item.inMs) }}—{{ clock(item.outMs) }}</li><li>时长：{{ secondsText(item.outMs - item.inMs) }} 秒（{{ candidateDurationDelta(item) }}）</li><li>必含词：<template v-if="candidateKeywordPreview(item).keyword">「{{ candidateKeywordPreview(item).keyword }}」{{ candidateKeywordPreview(item).matched ? '命中（原文预览）' : '未命中' }}<span class="hint">（保存时服务端复核）</span></template><template v-else>未设置必含词</template></li><li>主题线索：{{ item.topicEvidenceSentenceIds?.length ? item.topicEvidenceSentenceIds.length + ' 句' + (item.topicMatch === 'clues' ? '（部分主题线索）' : '（主题命中）') : (item.evidenceSentenceIds?.length ? item.evidenceSentenceIds.length + ' 句依据句' : '未标注') }}</li></ul>
          <ol class="candidate-sentences"><li v-for="sentence in candidateRangeSentences(item)" :key="sentence.id" :class="{ keyword: Array.isArray(item.keywordEvidenceSentenceIds) && item.keywordEvidenceSentenceIds.includes(sentence.id) }"><span class="hint">{{ secondsText(sentence.startMs) }}–{{ secondsText(sentence.endMs) }}s</span><p>{{ sentence.text }}<small v-if="Array.isArray(item.keywordEvidenceSentenceIds) && item.keywordEvidenceSentenceIds.includes(sentence.id)"> · 必含原话</small></p></li></ol>
          <div class="candidate-compare-actions"><button type="button" class="secondary" :disabled="!sourceUrl || !!sourceError" @click="playCandidateAlone(item)">{{ candidatePlayingKey === candidateKey(item) ? '暂停此候选' : '单独回听此候选' }}</button><button type="button" class="secondary" @click="toggleCandidateCompare(item)">移出</button></div>
        </article></div>
      </div>
      <button v-if="candidates !== null && submittedSentences.length" type="button" class="secondary" @click="chooseManually">从原文手选</button>
    </section></div>
    <section v-if="firstId" class="card editor"><div class="section-head"><div><span class="step">03</span><h2 ref="editorHeading" tabindex="-1" class="focus-heading">调整片段</h2></div><p>字幕修改不会改变原声</p></div><div class="row"><div><label for="first">开头句</label><select id="first" v-model="firstId"><option v-for="s in submittedSentences" :key="s.id" :value="s.id">{{ clock(s.startMs) }} {{ s.text }}</option></select></div><div><label for="last">结尾句</label><select id="last" v-model="lastId"><option v-for="s in submittedSentences" :key="s.id" :value="s.id">{{ clock(s.endMs) }} {{ s.text }}</option></select></div></div>
      <div class="range-summary" aria-live="polite"><p v-if="selectedRange.startMs !== undefined && selectedRange.endMs !== undefined && selectedRange.durationMs !== undefined">{{ preciseClock(selectedRange.startMs) }} — {{ preciseClock(selectedRange.endMs) }} · {{ secondsText(selectedRange.durationMs) }} 秒</p><p v-if="selectedRange.message" :class="selectedRange.valid ? 'warning' : 'error'">{{ selectedRange.message }}</p><p v-if="selectedRange.outsideEdits" class="warning">{{ selectedRange.outsideEdits }} 条已修改字幕在片段范围外，本次保存不会包含。</p></div>
      <p v-if="keywordCheckState === 'checking'" class="hint" role="status">正在核对所选原文中的必含词…</p><p v-else-if="keywordCheckState === 'missing'" class="error" role="status">所选原文不包含必含词；修改字幕不能改变原声，请调整片段或先移除必含词。</p><div v-else-if="keywordCheckState === 'error'"><p class="warning" role="status">暂时无法核对必含词，请检查连接并重试。</p><button type="button" class="secondary" @click="checkSelectedKeyword">重试核对</button></div>
      <label for="layout">画面构图</label><select id="layout" v-model="layout"><option value="contain">完整画面，留边</option><option value="cover">居中裁切</option></select><label for="caption-style">字幕样式</label><select id="caption-style" v-model="captionStyle"><option value="standard">标准白字（与原样式一致）</option><option value="bold">醒目加粗（大字号描边）</option><option value="minimal">轻量小字（半透明底条）</option></select><label for="highlight-words">关键词高亮（可选）</label><input id="highlight-words" v-model="highlightInput" maxlength="400" placeholder="用逗号分隔，如：阴天, 布光"><p class="hint">按字面匹配字幕文字中的关键词并以暖金色高亮，最多 20 个词、每词 20 字；字幕样式或高亮变更会随版本保存，旧版本还原时一并保留。外置 SRT 不含颜色标签。</p><p class="hint">字幕以输入的每句原文为一条，切换范围会保留正在编辑的文字。</p><div v-for="s in submittedSentences" :key="s.id" class="caption-row"><label :for="`caption-${s.id}`">{{ clock(s.startMs) }} · 原文 {{ s.text }}</label><input :id="`caption-${s.id}`" v-model="captionEdits[s.id]" maxlength="100"><p v-if="Array.from(captionEdits[s.id] || '').length > 28" class="warning">这条字幕较长，渲染时可能换成多行并缩小字号，仍可能遮挡画面或难以阅读。请检查样片，必要时按实际语音时间拆分原文。</p></div><p v-if="validationError" class="error" role="alert">{{ validationError }}</p><p v-if="validation" class="success" role="status">{{ validation }}</p><button type="button" class="primary" :disabled="validating || !selectedRange.valid" @click="validateEdit">{{ validating ? '正在校验…' : '校验当前片段' }}</button></section>
    <section v-if="firstId" class="card editor"><h2>本地版本</h2><p class="hint">版本保存在本地数据库；更改项目目标后须重新保存，修改转写需要创建新项目。新项目将在创建 7 天后撤销访问并进入清理。</p><p v-if="localProject" class="hint">项目编号 {{ localProject.id }} · 请保留编号以便恢复</p><button v-if="!localProject" type="button" class="secondary" :disabled="saving" @click="createProject">创建本地项目</button><button v-else type="button" class="secondary" :disabled="saving || !canSaveSelection" @click="saveRevision">保存片段</button><p v-if="saveMessage" role="status">{{ saveMessage }}</p>
      <details v-if="localProject && localProject.revision > 0"><summary>版本历史</summary><p class="hint">还原会创建新版本，并需要重新生成样片。可先对比任意两版字幕与样式，并直接下载对应版本字幕。</p><label for="history-revision">选择要还原的历史版本</label><select id="history-revision" v-model.number="selectedHistory" :disabled="saving || historyLoading"><option :value="0">请选择</option><option v-for="item in history" :key="item.revision" :value="item.revision" :disabled="!item.restorable || item.revision === localProject.revision">{{ compareOptionLabel(item) }}</option></select><p v-if="historyMessage" role="status" class="warning">{{ historyMessage }}</p><p><button type="button" class="secondary" :disabled="!selectedHistory || saving || uploadBusy || analysisBusy" @click="restoreHistory">还原为新版本</button> <button v-if="historyMore" type="button" class="secondary" :disabled="historyLoading" @click="loadHistory(true)">加载更多版本</button> <button type="button" class="secondary" :disabled="historyLoading" @click="loadHistory()">刷新版本</button></p>
        <div class="history-compare" aria-labelledby="history-compare-title">
          <h3 id="history-compare-title">版本对比预览</h3>
          <p class="hint">只读查看两个版本的字幕、时长与样式差异，不会修改当前编辑或项目版本。字幕时间显示为片内相对秒数（与实际 SRT 一致）。</p>
          <div class="row compare-selectors"><div><label for="compare-base">基准版本</label><select id="compare-base" v-model.number="compareBase" :disabled="compareLoading"><option :value="DRAFT_REVISION_ID">当前草稿（未保存）</option><option v-for="item in history" :key="'base-'+item.revision" :value="item.revision">{{ compareOptionLabel(item) }}</option></select></div><div><label for="compare-target">对比版本</label><select id="compare-target" v-model.number="compareTarget" :disabled="compareLoading"><option :value="DRAFT_REVISION_ID">当前草稿（未保存）</option><option v-for="item in history" :key="'target-'+item.revision" :value="item.revision">{{ compareOptionLabel(item) }}</option></select></div></div>
          <p v-if="compareLoading" class="hint" role="status">正在读取对比版本…</p>
          <p v-if="compareMessage" class="warning" role="status">{{ compareMessage }} <button type="button" class="secondary" :disabled="compareLoading" @click="loadComparisonDocuments">重新读取对比</button></p>
          <div class="compare-downloads"><template v-if="compareBase !== DRAFT_REVISION_ID"><button type="button" class="secondary" :disabled="!!historySrtRevision || saving" @click="downloadHistorySrt(compareBase)">下载第 {{ compareBase }} 版字幕</button></template><template v-if="compareTarget !== compareBase && compareTarget !== DRAFT_REVISION_ID"><button type="button" class="secondary" :disabled="!!historySrtRevision || saving" @click="downloadHistorySrt(compareTarget)">下载第 {{ compareTarget }} 版字幕</button></template></div>
          <div v-if="compareBase === DRAFT_REVISION_ID || compareTarget === DRAFT_REVISION_ID" class="draft-notice" :class="{ warning: draftStatus.dirty }">
            <strong>{{ draftStatus.dirty ? '当前草稿包含尚未保存的内容' : '当前草稿与已保存字幕/范围一致' }}</strong>
            <ul v-if="draftStatus.lines.length"><li v-for="line in draftStatus.lines" :key="line">{{ line }}</li></ul>
            <p class="hint">草稿来自当前页面编辑器，仅作对比预览，不会写入数据库或用于导出；草稿字幕时间同样按片内相对秒数显示。</p>
          </div>
          <p v-if="historySrtMessage" class="hint" :class="{ error: historySrtError }" role="status">{{ historySrtMessage }}</p>
          <template v-if="comparison">
            <div class="compare-meta"><strong>设置差异</strong><p class="hint">{{ comparisonCardTitle(comparison.base) }} → {{ comparisonCardTitle(comparison.target) }}<template v-if="comparison.base.restoredFromRevision || comparison.target.restoredFromRevision">（含由历史版本还原的版本）</template></p><p v-if="!comparison.metaChanges.length" class="hint">片段范围、构图、字幕样式和高亮设置一致。</p><ul v-else><li v-for="line in comparison.metaChanges" :key="line">{{ line }}</li></ul></div>
            <p class="compare-summary" role="status">{{ comparison.summaryText }}<template v-if="(comparison.base.revision !== DRAFT_REVISION_ID && !comparison.base.restorable) || (comparison.target.revision !== DRAFT_REVISION_ID && !comparison.target.restorable)">（含旧目标版本，仅作查看）</template></p>
            <ul class="compare-rows"><li v-for="row in comparison.rows" :key="row.key" class="compare-row" :data-diff="row.state"><div class="compare-row-head"><strong>{{ row.label }}</strong><span class="hint"># {{ row.after?.id || row.before?.id }}</span></div><div v-if="row.before" class="compare-side"><span class="compare-tag">{{ revisionSideLabel(comparison.base, '基准') }} · 片内 {{ secondsText(row.before.startMs) }}s–{{ secondsText(row.before.endMs) }}s</span><p>{{ row.before.text }}</p></div><div v-if="row.after" class="compare-side"><span class="compare-tag">{{ revisionSideLabel(comparison.target, '对比') }} · 片内 {{ secondsText(row.after.startMs) }}s–{{ secondsText(row.after.endMs) }}s</span><p>{{ row.after.text }}</p></div></li></ul>
          </template>
        </div>
      </details>
    </section>
    <section v-if="localProject && localProject.hasCurrentRevision" class="card editor"><h2>样片预览</h2><p class="hint">生成已保存版本的样片，编辑后需要重新保存并生成。</p><button type="button" class="secondary" :disabled="previewBusy || previewCancelBusy || saving" @click="requestPreview">{{ previewBusy ? '提交中…' : '生成当前版本样片' }}</button><button type="button" class="secondary" :disabled="subtitleDownloadBusy || saving" @click="downloadSubtitles">{{ subtitleDownloadBusy ? '字幕下载中…' : '下载当前版本字幕 (SRT)' }}</button><p v-if="subtitleDownloadState" role="status" class="hint">{{ subtitleDownloadState }}</p><p v-if="previewState" role="status" class="hint">{{ previewState }}</p><button v-if="previewJob && !previewReady" type="button" class="secondary" :disabled="previewCancelBusy" @click="pollPreview(previewJob, previewGeneration, localProject.revision)">刷新样片状态</button> <button v-if="['QUEUED', 'RUNNING'].includes(previewJobStatus)" type="button" class="secondary" :disabled="previewCancelBusy" @click="cancelMediaJob('preview')">{{ previewCancelBusy ? '取消中…' : '取消样片任务' }}</button><button v-if="['FAILED', 'CANCELLED'].includes(previewJobStatus)" type="button" class="secondary" :disabled="previewBusy || previewCancelBusy || saving" @click="retryMediaJob('preview')">{{ previewBusy ? '提交中…' : '重试样片' }}</button><video v-if="previewReady" class="player" :src="`/api/local/jobs/${previewJob}/media`" controls playsinline preload="metadata" aria-label="样片播放器"></video></section>
    <section v-if="localProject && localProject.hasCurrentRevision" class="card editor"><h2>高清导出</h2><p class="hint">请先检查当前版本的样片并核对下方字幕预览表。确认后生成 1080×1920 成片。</p>
      <div class="export-subtitle-preview" aria-labelledby="export-subtitle-preview-title">
        <h3 id="export-subtitle-preview-title">导出前字幕预览表（已保存第 {{ localProject.revision }} 版）</h3>
        <p v-if="savedExportDocLoading" class="hint" role="status">正在读取已保存字幕…</p>
        <p v-else-if="savedExportDocError" class="warning" role="status">{{ savedExportDocError }} <button type="button" class="secondary" @click="loadSavedExportDocument">重新读取字幕预览</button></p>
        <template v-else-if="savedExportDoc">
          <div class="export-preview-summary" :class="{ warning: exportPreviewSummary.warnings || exportPreviewSummary.invalid }" role="status">
            <strong>共 {{ exportPreviewSummary.total }} 行硬字幕 · 片长 {{ secondsText(savedExportDoc.durationMs) }} 秒</strong>
            <span> · {{ exportPreviewSummary.invalid ? `有 ${exportPreviewSummary.invalid} 行格式异常（须修改后重新保存）` : exportPreviewSummary.warnings ? `${exportPreviewSummary.warnings} 行有长字幕/时长预警，建议先核对样片` : '无长字幕或时长预警' }}</span>
          </div>
          <p class="hint">来源为服务端已保存的第 {{ localProject.revision }} 版字幕（与硬字幕渲染、SRT 同源），不含本地未保存修改。时间按片内相对秒数计；宽度与行数为近似估算（全角字按 2 单位，超 48 单位会缩字换行），以实际样片为准。</p>
          <p v-if="hasUnsavedEditChanges" class="warning">当前页面有未保存修改，不会进入本次导出；请先保存并重新生成样片。</p>
          <p v-else-if="!previewReady" class="hint">当前编辑与已保存版本一致；如刚修改过编辑器内容，请刷新项目或重新生成当前版本样片后再导出。</p>
          <div class="subtitle-table-wrap"><table class="subtitle-preview-table"><thead><tr><th scope="col">#</th><th scope="col">片内时间 / 时长</th><th scope="col">字幕文本</th><th scope="col">检查提示</th></tr></thead><tbody><tr v-for="row in exportPreviewRows" :key="'exp-'+row.id+'-'+row.index" :data-warning="row.invalid ? 'invalid' : row.warnings.length ? 'warn' : 'ok'"><td>{{ row.index }}</td><td>{{ secondsText(row.startMs) }}–{{ secondsText(row.endMs) }}s<span class="hint block">（{{ secondsText(row.durationMs) }}s）</span></td><td>{{ row.text }}<span class="hint block">{{ row.chars }} 字</span></td><td><template v-if="row.warnings.length"><span v-for="w in row.warnings" :key="w" class="warning block">{{ w }}</span></template><span v-else class="success">正常</span></td></tr></tbody></table></div>
        </template>
      </div>
      <button type="button" class="secondary" :disabled="!previewReady || exportBusy || exportCancelBusy || saving || hasUnsavedEditChanges || !!exportPreviewBlocking" @click="requestExport">{{ exportBusy ? '提交中…' : '确认并导出' }}</button><p v-if="exportState" class="hint" role="status">{{ exportState }}</p><button v-if="exportJob" type="button" class="secondary" :disabled="exportCancelBusy" @click="pollExport(exportJob, exportGeneration, exportRevision)">刷新导出状态</button> <button v-if="['QUEUED', 'RUNNING'].includes(exportJobStatus)" type="button" class="secondary" :disabled="exportCancelBusy" @click="cancelMediaJob('export')">{{ exportCancelBusy ? '取消中…' : '取消导出任务' }}</button><button v-if="['FAILED', 'CANCELLED'].includes(exportJobStatus)" type="button" class="secondary" :disabled="exportBusy || exportCancelBusy || saving" @click="retryMediaJob('export')">{{ exportBusy ? '提交中…' : '重试导出' }}</button><template v-if="exportReady"><video class="player" :src="`/api/local/jobs/${exportJob}/media`" controls playsinline preload="metadata" :aria-label="`第 ${exportRevision} 版成片播放器`" @error="exportPlaybackError = true" @loadedmetadata="exportPlaybackError = false"></video><p v-if="exportPlaybackError" class="warning" role="status">成片无法播放，请刷新导出状态或在支持的浏览器中打开。</p><a class="secondary download" :href="`/api/local/jobs/${exportJob}/media`" :download="`cutflow-v${exportRevision}.mp4`">下载第 {{ exportRevision }} 版成片</a></template></section>
    <footer>本地功能验证 · 请勿输入敏感或未经授权的内容</footer>
    </template>
  </main>
</template>
