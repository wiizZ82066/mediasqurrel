// 全局实时状态：任务列表 + WebSocket 订阅 + 通知中心 + toast
import { reactive } from 'vue'
import { api, pageWebVersion } from './api.js'
import { newerBatch } from './subscription-homepage.js'

export const store = reactive({
  activity: null,
  tasks: [],
  subs: [],
  subScans: {},
  subBatch: null,
  wsConnected: false,
  toasts: [],
  downloadState: { selectedId: '', drafts: {}, task: null },
  libraryState: null,
  homeState: { data: null, scrollTop: 0 },
  libraryRevision: 0,
  libraryAuthorsCollapsed: false,
  accountLogin: {
    pending: '',
    douyin: { status: 'pending', checked_at: null, saved: false, limited: false, revision: 0 },
    weibo: { status: 'pending', checked_at: null, saved: false, limited: false, revision: 0 },
  },
  preferences: { density: 'comfortable', default_volume: 50, viewer_motion: true },
  taskListState: { items: [], cursor: '', nextCursor: null, previous: [], status: '', q: '', scrollTop: 0, loaded: false },
})

const accountNames = { douyin: '抖音', weibo: '微博' }

export async function readAccountStatus() {
  const login = store.accountLogin
  const revisions = Object.fromEntries(Object.keys(accountNames).map(key => [key, ++login[key].revision]))
  let items
  try {
    items = (await api.accountStatus()).items
  } catch { /* Keep the last check time visible when the service cannot be reached. */ }
  for (const [platform, revision] of Object.entries(revisions)) {
    const state = login[platform]
    if (login.pending === platform || state.revision !== revision) continue
    const item = items?.[platform]
    if (item) Object.assign(state, { status: item.status, saved: item.saved, limited: item.limited, checked_at: item.checked_at })
    else state.status = 'unknown'
  }
}

export async function loginAccount(platform) {
  const login = store.accountLogin
  if (login.pending) return false
  const name = accountNames[platform]
  login.pending = platform
  ++login[platform].revision
  try {
    const result = await (platform === 'weibo' ? api.loginWeibo() : api.loginDouyin())
    if (!result.ok || !result.logged_in) throw new Error(result.detail || name + '登录未完成，可重新打开登录窗口。')
    Object.assign(login[platform], { saved: true, limited: false, status: 'signed_in', checked_at: new Date().toISOString() })
    toast(name + '登录成功，已保存到本机', 'success')
    return true
  } catch (error) {
    toast(error.message || name + '登录窗口打开失败，请重试。', 'error')
    return false
  } finally {
    ++login[platform].revision
    login.pending = ''
  }
}

let ws = null
let reconnectTimer = null
let taskRevision = 0
let pendingRefresh = null
const taskRevisions = new Map()
const taskListeners = new Set()

export function onTaskEvent(listener) {
  taskListeners.add(listener)
  return () => taskListeners.delete(listener)
}

function emitTaskEvent(message) {
  for (const listener of taskListeners) listener(message)
}

function trimTaskSummaries() {
  let completed = 0
  store.tasks = store.tasks.filter((task) =>
    ['queued', 'running'].includes(task.status) || completed++ < 100,
  )
  const retained = new Set(store.tasks.map((task) => task.id))
  for (const id of taskRevisions.keys()) if (!retained.has(id)) taskRevisions.delete(id)
}

export function upsertTaskSummary(task) {
  // Log payloads belong only to an explicitly opened task panel.
  const { logs, ...summary } = task
  taskRevisions.set(task.id, ++taskRevision)
  const index = store.tasks.findIndex((item) => item.id === task.id)
  if (index >= 0) store.tasks.splice(index, 1, summary)
  else store.tasks.unshift(summary)
  trimTaskSummaries()
}

export function removeTaskSummary(id) {
  pendingRefresh?.add(id)
  store.tasks = store.tasks.filter((task) => task.id !== id)
  taskRevisions.delete(id)
  if (store.downloadState.task?.id === id) store.downloadState.task = null
}

const terminalEvents = new Map()
const pendingEvents = new Map()
let eventTimer = null
function backgroundToast(key, text, kind, to) {
  const group = pendingEvents.get(key)
  if (group) group.count++
  else pendingEvents.set(key, { text, kind, to, count: 1 })
  if (!eventTimer) eventTimer = setTimeout(() => {
    eventTimer = null
    for (const [key, event] of pendingEvents) toast(event.text, event.kind, { key, to: event.to, count: event.count })
    pendingEvents.clear()
  }, 900)
}

export function connectWS() {
  if (ws) return
  const proto = location.protocol === 'https:' ? 'wss' : 'ws'
  const version = pageWebVersion()
  ws = new WebSocket(`${proto}://${location.host}/ws${version ? '?web=' + encodeURIComponent(version) : ''}`)

  ws.onopen = () => {
    store.wsConnected = true
    // REST restores durable snapshots; discard stale connection revisions.
    store.subScans = {}
    store.subBatch = null
    refreshTasks()
    refreshSubs().catch(() => {})
    api.subBatch().then(batch => { store.subBatch = newerBatch(store.subBatch, batch) }).catch(() => {})
    emitTaskEvent({ type: 'reconnect' })
  }
  ws.onclose = () => {
    store.wsConnected = false
    ws = null
    reconnectTimer = setTimeout(connectWS, 2000)
  }
  ws.onmessage = (ev) => {
    let msg
    try { msg = JSON.parse(ev.data) } catch { return }
    if (msg.type === 'library_updated' || msg.type === 'library_indexed') {
      store.libraryRevision++
    } else if (msg.type === 'task_deleted') {
      removeTaskSummary(msg.task_id)
    } else if (msg.type === 'task_update') {
      upsertTaskSummary(msg.task)
      if (!msg.task.metadata?.live && ['success', 'failed', 'interrupted'].includes(msg.task.status) && terminalEvents.get(msg.task.id) !== msg.task.status) {
        terminalEvents.set(msg.task.id, msg.task.status)
        if (terminalEvents.size > 1000) terminalEvents.delete(terminalEvents.keys().next().value)
        const success = msg.task.status === 'success'
        backgroundToast('task-' + msg.task.status, success ? '下载任务已完成' : '下载任务未完成，请查看任务记录', success ? 'success' : 'error', '/tasks')
      }
    } else if (msg.type === 'task_progress') {
      const task = store.tasks.find((t) => t.id === msg.task_id)
      if (task && ['queued', 'running'].includes(task.status)) {
        task.status = 'running'
        task.progress = msg.progress
        taskRevisions.set(task.id, ++taskRevision)
      }
    } else if (msg.type === 'sub_scan') {
      store.subScans[msg.sub_id] = msg.scan
      const sub = store.subs.find((s) => s.id === msg.sub_id)
      if (sub) applyScan(sub, msg.scan)
    } else if (msg.type === 'sub_batch') {
      store.subBatch = newerBatch(store.subBatch, msg.batch)
    } else if (msg.type === 'task_log') {
      // No global log retention. Open panels consume bounded, sequenced events.
    } else if (msg.type === 'notification') {
      backgroundToast('subscription-' + (msg.level || 'info'), `${msg.title}: ${msg.text}`, msg.level === 'error' ? 'error' : 'info', '/subs')
    }
    emitTaskEvent(msg)
  }
}

export async function refreshTasks() {
  // Track deletions only for the lifetime of this request. A newer refresh supersedes it.
  const removed = new Set()
  pendingRefresh = removed
  const before = taskRevision
  try {
    const result = await api.tasks()
    if (pendingRefresh !== removed) return
    const tasks = result.filter(task => !removed.has(task.id))
    const live = new Map(store.tasks.map((task) => [task.id, task]))
    const incoming = new Set(tasks.map((task) => task.id))
    const merged = tasks.map(({ logs, ...task }) =>
      (taskRevisions.get(task.id) || 0) > before ? live.get(task.id) || task : task,
    )
    for (const task of store.tasks) {
      if (!incoming.has(task.id) && (['queued', 'running'].includes(task.status) || (taskRevisions.get(task.id) || 0) > before)) {
        merged.push(task)
      }
    }
    store.tasks = merged.sort((a, b) => (b.created_at || '').localeCompare(a.created_at || ''))
    trimTaskSummaries()
  } catch { /* Keep the current summaries when the service is unavailable. */ }
  finally {
    if (pendingRefresh === removed) pendingRefresh = null
  }
}

function applyScan(sub, scan) {
  sub.scan = scan
  for (const field of ['last_scan_at', 'last_status', 'last_error']) {
    if (scan?.[field] != null) sub[field] = scan[field]
  }
}

export async function refreshSubs() {
  const subs = await api.subs()
  for (const sub of subs) {
    const live = store.subScans[sub.id]
    // A REST response in flight must not overwrite a newer WebSocket event.
    const scan = live && live.revision > (sub.scan?.revision || 0) ? live : sub.scan
    if (scan) store.subScans[sub.id] = scan
    applyScan(sub, scan)
  }
  store.subs = subs
}

let toastSeq = 0
const toastTimers = new Map()
export function dismissToast(id) {
  clearTimeout(toastTimers.get(id))
  toastTimers.delete(id)
  store.toasts = store.toasts.filter(item => item.id !== id)
}
export function toast(text, kind = 'info', options = {}) {
  const key = options.key || `${kind}:${text}`
  let item = store.toasts.find(t => t.key === key)
  if (item) {
    item.count += options.count || 1
    clearTimeout(toastTimers.get(item.id))
  } else {
    item = { id: ++toastSeq, key, text, kind, count: options.count || 1, to: options.to || '' }
    store.toasts.push(item)
    if (store.toasts.length > 3) dismissToast(store.toasts[0].id)
  }
  toastTimers.set(item.id, setTimeout(() => dismissToast(item.id), kind === 'error' ? 8000 : 5000))
}
