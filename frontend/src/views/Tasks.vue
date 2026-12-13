<script setup>
import { computed, nextTick, onBeforeUnmount, onMounted, reactive, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { api } from '../api.js'
import { store, onTaskEvent, upsertTaskSummary, removeTaskSummary, toast } from '../store.js'
import ActivityProgress from '../components/ActivityProgress.vue'
import PlatformLogo from '../components/PlatformLogo.vue'
import AppIcon from '../components/AppIcon.vue'
import Avatar from '../components/Avatar.vue'
import ContentText from '../components/ContentText.vue'
import RecordingClock from '../components/RecordingClock.vue'
import RecordingPlayer from '../components/RecordingPlayer.vue'
import { prepareRecordingPlayer } from '../recording-playback.js'
import { recordingOutcome, liveDuration, liveSize } from '../live-status.js'
import { taskAuthor, taskAuthorLabel, taskAuthorAvatar, taskTitle, taskPlatform, taskContentTime, mergeTaskSummary } from '../task-presentation.js'

const router = useRouter()
const route = useRoute()
const saved = store.taskListState
const tasks = ref([...saved.items])
const query = ref(saved.q)
const status = ref(saved.status)
const scope = ref(saved.scope || 'current')
const watching = ref(null)
const activeRecordings = computed(() => store.activity?.recordings || [])
const displayTasks = computed(() => {
  if (cursor.value || scope.value === 'deleted' || (status.value && status.value !== 'running')) return tasks.value
  const term = query.value.trim().toLocaleLowerCase()
  const savedIds = new Set(tasks.value.map(task => task.id))
  const live = activeRecordings.value.filter(record =>
    !savedIds.has('live-' + record.id) && [record.author, record.title, 'live-' + record.id, '抖音录播']
      .some(value => String(value || '').toLocaleLowerCase().includes(term)))
  return [...live.map(record => ({
    id: 'live-' + record.id, status: 'running', activeRecording: record, metadata: { live: record },
    author: record.author, author_avatar_url: record.sub_id ? '/api/subs/' + record.sub_id + '/avatar' : null,
    display_title: record.title, started_at: record.started_at, broadcast_started_at: record.broadcast_started_at,
  })), ...tasks.value]
})
function watchLive(record, fromStart) {
  watching.value = { recordId:record.id, author:record.author, title:record.title, fromStart }
}
function watchReplay(task) {
  watching.value = { entryId:task.metadata.live.entry_id, segmentId:replaySegmentId(task), author:taskAuthor(task), title:taskTitle(task) }
}
function replaySegmentId(task) {
  const live = task.metadata?.live
  return live?.merged_into && !live.is_aggregate ? live.id : undefined
}
const cursor = ref(saved.cursor)
const nextCursor = ref(saved.nextCursor)
const total = ref(saved.total ?? null)
const previous = ref([...saved.previous])
const loading = ref(false)
const error = ref('')
const changed = ref(false)
const busy = reactive({})
const revealing = reactive({})
const locatingTaskId = ref(null)
const locateNotice = ref('')
let locateController = null
let locateSequence = 0
const logs = reactive({})
const logElements = new Map()
const logRequests = new Map()
const liveUpdates = new Map()
const progressUpdates = new Map()
const detailUpdates = new Map()
let contentElement = null
let pageRequest = null
let pageSequence = 0
let debounceTimer = null
let disposed = false

const statusText = {
  queued: '排队中', running: '运行中', success: '已完成', failed: '失败',
  skipped: '已跳过', cancelled: '已取消', interrupted: '运行中断',
}
const isActive = (task) => ['queued', 'running'].includes(task.status)
const visibleTask = (task) => (!status.value || task.status === status.value)
  && Boolean(task.hidden) === (scope.value === 'deleted')
  && (scope.value !== 'current' || query.value.trim() || !task.metadata?.live?.merged_into)
const noTaskOutputYet = (task) => (['queued','skipped'].includes(task.status) || task.metadata?.live) && !task.entry_id && !task.output_rel && !task.output_dir

async function revealTask(task) {
  if (revealing[task.id] || noTaskOutputYet(task)) return
  revealing[task.id] = true
  try {
    await api.taskReveal(task.id)
    toast('已打开任务内容目录', 'success')
  } catch (failure) {
    toast(failure.message, 'error')
  } finally {
    delete revealing[task.id]
  }
}

function formatTime(value) {
  if (!value) return '—'
  const date = new Date(value)
  if (Number.isNaN(date.getTime())) return value
  return new Intl.DateTimeFormat('zh-CN', {
    year: 'numeric', month: '2-digit', day: '2-digit', hour: '2-digit',
    minute: '2-digit', second: '2-digit', hour12: false,
  }).format(date)
}

function closeLogs(id) {
  logRequests.get(id)?.abort()
  logRequests.delete(id)
  logElements.delete(id)
  delete logs[id]
}

function rememberList() {
  Object.assign(saved, {
    items: [...tasks.value], cursor: cursor.value, nextCursor: nextCursor.value,
    total: total.value,
    previous: [...previous.value], status: status.value, q: query.value, scope: scope.value,
    scrollTop: contentElement?.scrollTop || 0, loaded: true,
  })
}

function followingNewTasks(target) {
  return !target && !query.value.trim() && scope.value === 'current'
    && !Object.keys(logs).length && !(contentElement?.scrollTop > 8)
}

async function loadPage({ target = cursor.value, reset = false, restore = false, catchUp = true } = {}) {
  pageRequest?.abort()
  const controller = new AbortController()
  pageRequest = controller
  const sequence = ++pageSequence
  loading.value = true
  error.value = ''
  liveUpdates.clear()
  progressUpdates.clear()
  detailUpdates.clear()
  try {
    const result = await api.taskPage({ cursor: target, status: status.value, q: query.value.trim(), scope: scope.value, signal: controller.signal })
    if (disposed || sequence !== pageSequence) return false
    const newlyActive = followingNewTasks(target) && [...liveUpdates.values()].some(task =>
      isActive(task) && visibleTask(task) && !result.items.some(item => item.id === task.id))
    if (newlyActive && catchUp) return loadPage({ target, reset, restore, catchUp: false })
    tasks.value = result.items.map((task) => {
      const latest = liveUpdates.has(task.id) ? mergeTaskSummary(task, liveUpdates.get(task.id)) : task
      if (detailUpdates.has(task.id)) Object.assign(latest, detailUpdates.get(task.id))
      return isActive(latest) && progressUpdates.has(task.id) ? { ...latest, progress: progressUpdates.get(task.id) } : latest
    })
      .filter(visibleTask)
    cursor.value = target
    nextCursor.value = result.next_cursor
    total.value = result.total ?? null
    if (reset) previous.value = []
    const visible = new Set(tasks.value.map((task) => task.id))
    for (const id of Object.keys(logs)) if (!visible.has(id)) closeLogs(id)
    changed.value = newlyActive
    loading.value = false
    await nextTick()
    if (disposed || sequence !== pageSequence) return false
    if (contentElement) contentElement.scrollTop = restore ? saved.scrollTop : 0
    rememberList()
    return true
  } catch (failure) {
    if (sequence === pageSequence && failure.name !== 'AbortError') error.value = failure.message
    return false
  } finally {
    if (sequence === pageSequence) loading.value = false
  }
}

watch(() => activeRecordings.value.map(record => record.id), (current, before) => {
  if (!cursor.value && scope.value !== 'deleted' && before.some(id => !current.includes(id))) {
    loadPage({ target: '', restore: true })
  }
})

watch([query, status, scope], (values, old) => {
  clearTimeout(debounceTimer)
  pageRequest?.abort()
  ++pageSequence
  loading.value = true
  debounceTimer = setTimeout(() => loadPage({ target: '', reset: true }), values[0] !== old[0] ? 350 : 0)
})

async function nextPage() {
  if (!nextCursor.value || loading.value) return
  const before = cursor.value
  if (await loadPage({ target: nextCursor.value })) previous.value.push(before)
}

async function previousPage() {
  if (!previous.value.length || loading.value) return
  const before = previous.value[previous.value.length - 1]
  if (await loadPage({ target: before })) previous.value.pop()
}

function scrollLog(id) {
  nextTick(() => {
    const view = logs[id]
    const element = logElements.get(id)
    if (view?.mode === 'live' && view.follow && element) element.scrollTop = element.scrollHeight
  })
}

function mergeLogs(view, incoming, baseCursor = null) {
  const lines = new Map(view.items.map((line) => [line.seq, line]))
  for (const line of incoming) if (Number.isInteger(line.seq)) lines.set(line.seq, line)
  if (baseCursor != null) view.liveCursor = baseCursor
  if (view.liveCursor != null) while (lines.has(view.liveCursor + 1)) ++view.liveCursor
  const all = [...lines.values()].sort((a, b) => a.seq - b.seq)
  view.items = all.slice(-500)
  if (all.length > 500) view.notice = '实时窗口保留最近 500 条；较早日志可从头分页查看。'
}

function beginLogRequest(id) {
  logRequests.get(id)?.abort()
  const controller = new AbortController()
  logRequests.set(id, controller)
  const view = logs[id]
  const sequence = ++view.sequence
  view.loading = true
  view.error = ''
  return { view, controller, sequence }
}

function currentLogRequest(id, view, sequence) {
  return !disposed && logs[id] === view && view.sequence === sequence
}

async function loadLatest(id) {
  if (!logs[id]) return
  const { view, controller, sequence } = beginLogRequest(id)
  view.mode = 'live'
  view.follow = true
  view.items = []
  view.liveCursor = null
  view.historyStack = []
  view.notice = ''
  try {
    const result = await api.taskLogs(id, { tail: true, limit: 200, signal: controller.signal })
    if (!currentLogRequest(id, view, sequence)) return
    mergeLogs(view, result.items, result.next_cursor || 0)
    scrollLog(id)
  } catch (failure) {
    if (currentLogRequest(id, view, sequence) && failure.name !== 'AbortError') view.error = failure.message
  } finally {
    if (currentLogRequest(id, view, sequence)) {
      view.loading = false
      if (view.items.some((line) => line.seq > view.liveCursor + 1)) catchUpLogs(id)
    }
  }
}

async function catchUpLogs(id) {
  const current = logs[id]
  if (!current || current.mode !== 'live' || current.loading || current.liveCursor == null) return
  const { view, controller, sequence } = beginLogRequest(id)
  try {
    const result = await api.taskLogs(id, { after: view.liveCursor, limit: 500, signal: controller.signal })
    if (!currentLogRequest(id, view, sequence)) return
    mergeLogs(view, result.items, result.next_cursor)
    if (result.has_more) {
      const latest = await api.taskLogs(id, { tail: true, limit: 500, signal: controller.signal })
      if (!currentLogRequest(id, view, sequence)) return
      view.items = []
      mergeLogs(view, latest.items, latest.next_cursor)
      view.notice = '已恢复最新 500 条日志；断开期间的完整日志可从头分页查看。'
    }
    scrollLog(id)
  } catch (failure) {
    if (currentLogRequest(id, view, sequence) && failure.name !== 'AbortError') view.error = failure.message
  } finally {
    if (currentLogRequest(id, view, sequence)) view.loading = false
  }
}

async function loadHistory(id, after = 0, direction = 'start') {
  if (!logs[id]) return
  const { view, controller, sequence } = beginLogRequest(id)
  const oldAfter = view.historyAfter
  view.mode = 'history'
  view.follow = false
  try {
    const result = await api.taskLogs(id, { after, limit: 200, signal: controller.signal })
    if (!currentLogRequest(id, view, sequence)) return
    if (direction === 'next') view.historyStack.push(oldAfter)
    else if (direction === 'previous') view.historyStack.pop()
    else view.historyStack = []
    view.items = result.items
    view.historyAfter = after
    view.historyNext = result.next_cursor
    view.hasMore = result.has_more
    view.notice = ''
    await nextTick()
    const element = logElements.get(id)
    if (element) element.scrollTop = 0
  } catch (failure) {
    if (currentLogRequest(id, view, sequence) && failure.name !== 'AbortError') view.error = failure.message
  } finally {
    if (currentLogRequest(id, view, sequence)) view.loading = false
  }
}

function toggleLogs(id) {
  if (logs[id]) return closeLogs(id)
  logs[id] = {
    items: [], mode: 'live', liveCursor: null, sequence: 0, loading: false,
    follow: true, notice: '', error: '', historyAfter: 0, historyNext: 0,
    historyStack: [], hasMore: false,
  }
  loadLatest(id)
}

function onLogScroll(id, event) {
  const element = event.target
  if (logs[id]?.mode === 'live') logs[id].follow = element.scrollHeight - element.scrollTop - element.clientHeight < 40
}

const unsubscribe = onTaskEvent((event) => {
  if (event.type === 'task_deleted' || event.type === 'task_restored') {
    if (busy[event.task_id]) return  // The initiating tab refreshes after the HTTP response.
    rememberList()
    const leaving = (event.type === 'task_deleted') !== (scope.value === 'deleted')
    if (leaving) {
      closeLogs(event.task_id)
      tasks.value = tasks.value.filter(item => item.id !== event.task_id)
    }
    refreshAfterRemoval()
  } else if (event.type === 'task_update') {
    if (scope.value === 'deleted') return
    if (loading.value) {
      liveUpdates.set(event.task.id, mergeTaskSummary(liveUpdates.get(event.task.id), event.task))
      progressUpdates.delete(event.task.id)
    }
    const index = tasks.value.findIndex((task) => task.id === event.task.id)
    if (index >= 0) {
      if (!visibleTask(event.task)) {
        tasks.value.splice(index, 1)
        closeLogs(event.task.id)
        changed.value = true
      } else tasks.value.splice(index, 1, mergeTaskSummary(tasks.value[index], event.task))
    } else if (!loading.value && isActive(event.task) && visibleTask(event.task) && followingNewTasks(cursor.value)) {
      loadPage({ target: '' })
    } else changed.value = true
  } else if (event.type === 'library_indexed') {
    const details = Object.fromEntries(['author', 'author_avatar_url', 'display_title', 'published_at']
      .filter(key => event[key]).map(key => [key, event[key]]))
    const task = tasks.value.find(item => item.id === event.task_id)
    if (task) Object.assign(task, details)
    if (loading.value) detailUpdates.set(event.task_id, details)
  } else if (event.type === 'task_progress') {
    if (loading.value) progressUpdates.set(event.task_id, event.progress)
    const task = tasks.value.find((item) => item.id === event.task_id)
    if (task && isActive(task)) task.progress = event.progress
  } else if (event.type === 'task_log') {
    const view = logs[event.task_id]
    if (view?.mode === 'live') {
      mergeLogs(view, [event.log])
      scrollLog(event.task_id)
      if (view.liveCursor != null && event.log.seq > view.liveCursor + 1) catchUpLogs(event.task_id)
    }
  } else if (event.type === 'reconnect') {
    for (const id of Object.keys(logs)) catchUpLogs(id)
    rememberList()
    loadPage({ restore: true })
  }
})

async function act(task, action) {
  if (busy[task.id]) return
  busy[task.id] = true
  try {
    if (action === 'cancel') {
      await api.cancelTask(task.id)
      toast('已发送取消请求', 'info')
    } else if (action === 'retry') {
      const retried = await api.retryTask(task.id)
      upsertTaskSummary(retried)
      toast('已创建重试任务，原任务与日志已保留', 'success')
      query.value = ''
      status.value = ''
      await nextTick()
      clearTimeout(debounceTimer)
      await loadPage({ target: '', reset: true })
    } else if (action === 'deleteRecord') {
      if (!(await api.deleteTask(task.id)).ok) throw new Error('当前记录无法删除，请刷新后重试')
      removeTaskSummary(task.id)
      closeLogs(task.id)
      tasks.value = tasks.value.filter((item) => item.id !== task.id)
      await refreshAfterRemoval()
      toast('记录已移入“已删除”，可随时恢复', 'success')
    } else if (action === 'restore') {
      if (!(await api.restoreTask(task.id)).ok) throw new Error('这条记录已发生变化，请刷新列表')
      tasks.value = tasks.value.filter((item) => item.id !== task.id)
      await refreshAfterRemoval()
      toast('任务记录已恢复，可再次查看详细日志', 'success')
    } else if (action === 'deleteLogs') {
      if (!window.confirm('永久删除这条任务的全部详细日志？任务记录和媒体文件会保留，此操作无法撤销。')) return
      await api.deleteTaskLogs(task.id)
      closeLogs(task.id)
      toast('详细日志已删除，任务记录与媒体文件已保留', 'success')
    }
  } catch (failure) {
    toast(failure.message, 'error')
  } finally {
    delete busy[task.id]
  }
}

async function refreshAfterRemoval() {
  if (!tasks.value.length && previous.value.length) await previousPage()
  else await loadPage({ restore: true })
}

async function gotoLibrary(task) {
  if (disposed || (locateController && locatingTaskId.value === task.id)) return
  rememberList()
  locateController?.abort()
  const controller = new AbortController()
  locateController = controller
  const sequence = ++locateSequence
  locatingTaskId.value = task.id; locateNotice.value = '正在定位媒体内容…'
  try {
    const located = await api.libraryLocate({ task_id: task.id }, controller.signal, {
      onIndexing: message => { if (!disposed && sequence === locateSequence) locateNotice.value = message },
    })
    if (disposed || sequence !== locateSequence) return
    const query = { entry_id: located.entry_id }
    const segment = replaySegmentId(task)
    if (segment) query.segment_id = segment
    router.push({ path: '/library', query })
  } catch (error) {
    if (!disposed && sequence === locateSequence && error.name !== 'AbortError') {
      toast(error.code === 'LIBRARY_INDEXING' ? '媒体库索引仍在同步，可稍后再次查看。' : '无法定位此任务的内容：' + error.message, 'info')
    }
  } finally {
    if (sequence === locateSequence) { locateController = null; locatingTaskId.value = null; locateNotice.value = '' }
  }
}

onMounted(async () => {
  contentElement = document.querySelector('.content')
  if (route.query.task) {
    scope.value = 'current'
    query.value = String(route.query.task)
    status.value = ''
    await nextTick()
    clearTimeout(debounceTimer)
    loadPage({ target: '', reset: true })
  } else loadPage({ restore: saved.loaded })
})

onBeforeUnmount(() => {
  rememberList()
  disposed = true
  ++locateSequence; locateController?.abort()
  unsubscribe()
  clearTimeout(debounceTimer)
  pageRequest?.abort()
  for (const id of Object.keys(logs)) closeLogs(id)
  liveUpdates.clear()
  progressUpdates.clear()
  detailUpdates.clear()
})
</script>

<template>
  <div class="view-root task-view">
    <h1 class="page-title">任务与历史</h1>
    <div class="card task-filters">
      <label class="search-field">搜索任务<input v-model="query" class="input" type="search" placeholder="博主、标题、平台、链接或任务 ID" /></label>
      <label>状态<select v-model="status" class="select"><option value="">全部状态</option><option v-for="(label, value) in statusText" :key="value" :value="value">{{ label }}</option></select></label>
      <label>记录范围<select v-model="scope" class="select"><option value="current">任务记录</option><option value="segments">含录播分段</option><option value="deleted">已删除</option></select></label>
      <button class="btn btn-ghost" :disabled="loading" @click="loadPage({ target: '', reset: true })">刷新列表</button>
    </div>
    <p v-if="changed" class="update-note" role="status">任务有更新。刷新列表以查看新增任务。</p>
    <p v-if="loading" class="list-message" role="status">正在加载任务…</p>
    <div v-if="error" class="error-box" role="alert">{{ error }} <button class="btn btn-ghost btn-sm" @click="loadPage()">重试</button></div>
    <div v-if="!loading && !error && !displayTasks.length" class="card empty">
      <svg class="empty-mark" viewBox="0 0 48 48" fill="none" aria-hidden="true"><rect x="11" y="8" width="26" height="34" rx="5" fill="#e8f1ff" stroke="#5287ca" stroke-width="2"/><path d="M18 19h12M18 26h12M18 33h7" stroke="#5287ca" stroke-width="2" stroke-linecap="round"/><rect x="19" y="5" width="10" height="6" rx="2" fill="#84b1e8"/></svg>
      <p>{{ query || status ? '没有符合条件的任务' : scope === 'deleted' ? '没有已删除的记录' : '还没有下载或录播记录' }}</p>
      <router-link v-if="scope !== 'deleted'" to="/download" class="btn btn-primary">开始下载</router-link>
    </div>
    <div class="task-list" :aria-busy="loading">
      <article v-for="task in displayTasks" :key="task.id" class="card task-card" :data-recording="task.activeRecording ? task.activeRecording.status : undefined">
        <component :is="task.activeRecording ? 'div' : 'button'" class="task-head" :aria-expanded="task.activeRecording ? undefined : !!logs[task.id]" :aria-controls="task.activeRecording ? undefined : 'logs-'+task.id" :disabled="task.hidden || undefined" @click="!task.activeRecording && toggleLogs(task.id)">
          <span class="task-info">
            <span class="task-author-row">
              <Avatar :src="taskAuthorAvatar(task)" :name="taskAuthor(task)" :size="34"/>
              <PlatformLogo v-if="['weibo','douyin'].includes(taskPlatform(task))" :platform="taskPlatform(task)" :size="24"/>
              <span class="task-author" :class="{unknown:!taskAuthor(task)}">{{ taskAuthorLabel(task) }}</span>
              <span v-if="task.metadata?.live" class="task-kind">录播</span>
            </span>
            <span class="task-content-row">
              <time v-if="taskContentTime(task).value" class="task-time" :datetime="taskContentTime(task).value" :title="taskContentTime(task).label + '时间'">{{ taskContentTime(task).label }} {{ formatTime(taskContentTime(task).value) }}</time>
              <span v-else class="task-time">{{ taskContentTime(task).label }}时间未知</span>
              <ContentText class="task-title" :text="taskTitle(task)" :platform="taskPlatform(task)"/>
            </span>
          </span>
          <span class="tag" :class="'tag-' + task.status"><span class="dot"></span>{{ task.metadata?.live ? recordingOutcome(task.metadata.live) : statusText[task.status] || task.status }}</span>
          <span v-if="!task.activeRecording" class="chevron" aria-hidden="true">{{ logs[task.id] ? '−' : '+' }}</span>
        </component>
        <p v-if="task.hidden" class="attempt-note">恢复记录后可查看原有日志。</p>
        <p v-if="task.media_recycled" class="attempt-note">媒体已移入回收站。</p>
        <p v-if="task.parent_task_id" class="attempt-note">第 {{ task.attempt || 2 }} 次尝试 · 原任务 {{ task.parent_task_id }}</p>
        <p v-if="task.activeRecording" class="recording-facts">已录制 <RecordingClock :record="task.activeRecording" :sampled-at="store.activity?.sampledAt"/><span v-if="task.activeRecording.bytes != null"> · {{ liveSize(task.activeRecording.bytes) }}</span></p>
        <p v-else-if="task.metadata?.live" class="attempt-note">录播 {{liveDuration(task.metadata.live.duration_seconds)}} · {{liveSize(task.metadata.live.bytes)}} · 弹幕 {{task.metadata.live.chat_messages || 0}} 条<span v-if="task.finished_at"> · 结束于 <time :datetime="task.finished_at">{{formatTime(task.finished_at)}}</time></span></p>
        <p v-else-if="task.status === 'interrupted'" class="interrupted-note">程序退出时下载尚未结束。可创建新任务重试，不会自动续传。</p>
        <p v-if="task.error" class="task-error">{{ task.error }}</p>
        <ActivityProgress v-if="!task.metadata?.live" download :progress="task.progress" :status="task.status" :label="`${task.script_name}进度`">
          <template v-if="task.status === 'success'" #message-suffix>
            <span class="completion-time"> · <time v-if="task.finished_at" :datetime="task.finished_at" title="下载完成时间">{{ formatTime(task.finished_at) }}</time><span v-else>完成时间未记录</span></span>
          </template>
        </ActivityProgress>
        <div v-if="task.activeRecording" class="task-actions">
          <button class="btn btn-primary btn-sm" @pointerenter="prepareRecordingPlayer" @focus="prepareRecordingPlayer" @click="watchLive(task.activeRecording, false)">追看录播</button>
          <button class="btn btn-ghost btn-sm" @pointerenter="prepareRecordingPlayer" @focus="prepareRecordingPlayer" @click="watchLive(task.activeRecording, true)">从头回看</button>
          <RouterLink class="btn btn-ghost btn-sm" :to="{ path:'/subs', query:{live:task.activeRecording.sub_id} }">直播录制详情</RouterLink>
        </div>
        <div v-else class="task-actions">
          <button v-if="!task.hidden" class="btn btn-ghost btn-sm" @click="toggleLogs(task.id)">{{ logs[task.id] ? '收起日志' : '查看日志' }}</button>
          <button v-if="!task.media_recycled && !task.hidden" class="btn btn-ghost btn-sm" :disabled="revealing[task.id] || noTaskOutputYet(task)" :title="noTaskOutputYet(task) ? '尚未生成内容目录' : '在文件资源管理器中打开任务内容目录'" @click="revealTask(task)"><AppIcon name="folder" :size="18"/>{{revealing[task.id] ? '正在打开…' : '打开文件夹'}}</button>
          <button v-if="isActive(task)" class="btn btn-danger-ghost btn-sm" :disabled="busy[task.id]" @click="act(task, 'cancel')">取消任务</button>
          <template v-else-if="!task.hidden">
            <button v-if="task.metadata?.live?.entry_id && !task.media_recycled" class="btn btn-primary btn-sm" @click="watchReplay(task)">播放回放</button>
            <button v-if="!task.metadata?.live && ['failed', 'cancelled', 'interrupted'].includes(task.status)" class="btn btn-primary btn-sm" :disabled="busy[task.id]" @click="act(task, 'retry')">创建重试任务</button>
            <RouterLink v-if="task.metadata?.live?.sub_id" class="btn btn-ghost btn-sm" :to="{path:'/subs',query:{live:task.metadata.live.sub_id}}">直播录制详情</RouterLink>
            <button v-if="!task.media_recycled && (task.metadata?.live ? task.metadata.live.entry_id : task.output_rel)" class="btn btn-ghost btn-sm" :disabled="locatingTaskId === task.id" @click="gotoLibrary(task)">{{ locatingTaskId === task.id ? '正在同步索引…' : '在媒体库查看' }}</button>
            <button class="btn btn-ghost btn-sm" :disabled="busy[task.id]" @click="act(task, 'deleteRecord')">删除记录</button>
            <button class="btn btn-danger-ghost btn-sm" :disabled="busy[task.id]" @click="act(task, 'deleteLogs')">删除详细日志</button>
          </template>
          <button v-if="task.hidden" class="btn btn-ghost btn-sm" :disabled="busy[task.id]" @click="act(task, 'restore')">恢复任务记录</button>
        </div>
        <p v-if="locatingTaskId === task.id" class="task-outdir" role="status">{{ locateNotice }}</p>
        <section v-if="logs[task.id]" :id="`logs-${task.id}`" class="log-panel" aria-label="任务详细日志">
          <div class="log-tools">
            <span>{{ logs[task.id].mode === 'live' ? '实时日志' : '历史日志' }}</span>
            <button class="btn btn-ghost btn-sm" :disabled="logs[task.id].loading" @click="loadHistory(task.id)">从头查看</button>
            <template v-if="logs[task.id].mode === 'history'">
              <button class="btn btn-ghost btn-sm" :disabled="logs[task.id].loading || !logs[task.id].historyStack.length" @click="loadHistory(task.id, logs[task.id].historyStack.at(-1), 'previous')">上一页</button>
              <button class="btn btn-ghost btn-sm" :disabled="logs[task.id].loading || !logs[task.id].hasMore" @click="loadHistory(task.id, logs[task.id].historyNext, 'next')">下一页</button>
              <button class="btn btn-ghost btn-sm" @click="loadLatest(task.id)">返回实时</button>
            </template>
            <button v-else-if="!logs[task.id].follow" class="btn btn-ghost btn-sm" @click="logs[task.id].follow = true; scrollLog(task.id)">跟随最新</button>
            <span v-if="logs[task.id].loading" role="status">加载中…</span>
          </div>
          <p v-if="logs[task.id].notice" class="log-notice">{{ logs[task.id].notice }}</p>
          <p v-if="logs[task.id].error" class="task-error" role="alert">{{ logs[task.id].error }} <button class="btn btn-ghost btn-sm" @click="logs[task.id].mode === 'live' ? loadLatest(task.id) : loadHistory(task.id, logs[task.id].historyAfter)">重新加载</button></p>
          <div class="terminal" :ref="element => element ? logElements.set(task.id, element) : logElements.delete(task.id)" role="log" aria-live="off" tabindex="0" @scroll="onLogScroll(task.id, $event)">
            <div v-for="line in logs[task.id].items" :key="line.seq" class="t-line"><span class="t-time">{{ formatTime(line.time) }}</span><span class="line-number">#{{ line.seq }}</span>{{ line.text }}</div>
            <div v-if="!logs[task.id].items.length && !logs[task.id].loading" class="t-line">{{ isActive(task) ? '等待任务输出…' : '没有可显示的详细日志。' }}</div>
          </div>
        </section>
      </article>
    </div>
    <nav v-if="displayTasks.length || previous.length" class="pagination" aria-label="任务分页"><button class="btn btn-ghost" :disabled="loading || !previous.length" @click="previousPage">上一页</button><span>第 {{ previous.length + 1 }} 页 · 本页 {{ displayTasks.length }} 条<span v-if="total != null && !activeRecordings.length"> · 共 {{ total }} 条</span><small v-if="!loading && !nextCursor">已到最后一页</small></span><button class="btn btn-ghost" :disabled="loading || !nextCursor" @click="nextPage">下一页</button></nav>
    <RecordingPlayer v-if="watching" :target="watching" @close="watching=null"/>
  </div>
</template>

<style scoped>
.recording-facts { margin-top:10px; color:var(--text-2); font-variant-numeric:tabular-nums; }
.task-card[data-recording] .task-head { cursor:default; }
.task-filters { display: flex; gap: 16px; align-items: flex-end; margin-bottom: 18px; }
.task-filters label { display: grid; gap: 7px; font-size: 12.5px; color: var(--text-2); }
.search-field { flex: 1; min-width: 160px; }
.task-filters .select { min-width: 140px; }
.task-filters .btn { flex-shrink: 0; }
.task-list { display: flex; flex-direction: column; gap: 14px; }
.task-card { padding: 18px 22px; }
.task-head { display: flex; align-items: center; gap: 14px; width: 100%; border: 0; background: transparent; text-align: left; padding: 0; color: inherit; font: inherit; cursor: pointer; }
.task-head:focus-visible { outline: 2px solid var(--blue); outline-offset: 5px; border-radius: 8px; }
.task-info { flex: 1; min-width: 0; display: grid; gap: 9px; }
.task-author-row { display:flex;align-items:center;gap:8px;min-width:0; }
.task-author { font-size:14.5px;font-weight:650;line-height:1.6;overflow-wrap:anywhere;min-width:0; }
.task-author.unknown { color:var(--text-2);font-weight:500; }
.task-kind { font-size:11px;color:var(--text-2);background:#f0f1f3;padding:2px 7px;border-radius:8px;white-space:nowrap; }
.task-content-row { display:flex;align-items:baseline;gap:12px;min-width:0; }
.task-time { font-size:11.5px;color:var(--text-2);white-space:nowrap;font-variant-numeric:tabular-nums; }
.completion-time { display:inline-block;font-variant-numeric:tabular-nums; }
.task-title { font-size:12.5px;line-height:1.65;overflow-wrap:anywhere;min-width:0;display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden; }
.task-head .tag { flex-shrink: 0; }
.chevron { font-size: 20px; color: var(--text-2); line-height: 1; }
.task-actions { margin-top: 12px; display: flex; align-items: center; gap: 9px; flex-wrap: wrap; }
.task-outdir, .attempt-note, .interrupted-note { font-size: 12px; color: var(--text-2); overflow-wrap: anywhere; margin: 10px 0 0; }
.interrupted-note { color: #986219; }
.tag-interrupted { background: #fff0d7; color: #986219; }
.task-error, .error-box { font-size: 12.5px; color: #ba4034; overflow-wrap: anywhere; }
.error-box { padding: 12px; background: #fff0ee; border-radius: 12px; margin-bottom: 14px; }
.log-panel { margin-top: 14px; border-top: 1px solid rgba(0,0,0,.07); padding-top: 12px; }
.log-tools { display: flex; align-items: center; flex-wrap: wrap; gap: 8px; font-size: 12px; color: var(--text-2); }
.terminal { margin-top: 10px; max-height: 360px; min-height: 76px; overflow: auto; }
.t-line { white-space: pre-wrap; overflow-wrap: anywhere; }
.t-time { display: inline-block; min-width: 156px; font-variant-numeric: tabular-nums; }
.line-number { color: #939aad; margin-right: 9px; }
.log-notice, .update-note, .list-message { font-size: 12.5px; color: var(--text-2); margin: 10px 0; }
.pagination { display: flex; align-items: center; justify-content: center; gap: 18px; margin: 24px 0; font-size: 12.5px; color: var(--text-2); }
.pagination>span { text-align:center; }.pagination small { display:block;margin-top:5px;font-size:12px; }
.empty-mark { width: 48px; height: 48px; margin-bottom: 12px; }
.empty a { text-decoration: none; }
.task-view :deep(.btn), .task-card { transition: none; }
.task-view :deep(.btn:active), .task-view :deep(.btn:hover) { transform: none; }
@media (max-width: 760px) {
  .task-filters { flex-wrap: wrap; gap: 12px; }
  .search-field { flex-basis: 100%; }
  .task-filters label:not(.search-field) { flex: 1; }
  .task-card { padding: 16px; }
  .task-head { gap: 9px; flex-wrap: wrap; }
  .task-head .task-info { flex-basis:100%; }
  .task-content-row { flex-wrap:wrap;gap:3px 10px; }
  .task-head .tag { margin-left:0; }
  .chevron { margin-left: auto; }
  .pagination { gap: 9px; }
}
</style>
