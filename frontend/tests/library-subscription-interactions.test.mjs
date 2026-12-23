import { buildLibraryRows, libraryBatchSize, visibleLibraryRows, mergeLibraryEntries, shouldLoadNextLibraryBatch } from '../src/library-layout.js'
import { subscriptionHomepage, newerBatch } from '../src/subscription-homepage.js'
import { scanCoverageNotice, scanStatusText, scanBadge } from '../src/subscription-scan.js'
import { liveLabels, liveDuration, liveSize } from '../src/live-status.js'
import { taskAuthor, taskTitle, taskPlatform, taskContentTime, mergeTaskSummary } from '../src/task-presentation.js'
import { homeTime, homeThumbnail, nextScanLabel } from '../src/home-presentation.js'
import { livePresentation, recordingOutcome, laterOfflineCheck } from '../src/live-status.js'
import { mediaProfile, mediaUrl, itemLocation, segmentTime } from '../src/viewer-presentation.js'
import { createRecordingPlayback } from '../src/recording-playback.js'
import { resumeGalleryIndex, trackVideoPosition } from '../src/playback.js'
import { api as accountApi } from '../src/api.js'
import { store as accountStore, loginAccount, readAccountStatus, dismissToast, refreshTasks, removeTaskSummary } from '../src/store.js'
import assert from 'node:assert/strict'
import fs from 'node:fs'
import { createRequire } from 'node:module'
import { fileURLToPath } from 'node:url'
import { after, test } from 'node:test'

const require = createRequire(new URL('../package.json', import.meta.url))
const { parse, compileScript, compileTemplate } = require('@vue/compiler-sfc')
const vue = require('vue')

// Execute the real SFC setup and watchers with in-memory API/media doubles.
// Browser layout, pointer dispatch and video decoding remain browser QA concerns.
const originalGlobals = Object.fromEntries(['document', 'window', 'Image'].map(key => [key, globalThis[key]]))
globalThis.document = { querySelector: () => null, activeElement: null, addEventListener: () => {}, removeEventListener: () => {} }
globalThis.window = { addEventListener: () => {}, matchMedia: () => ({ matches: true }), removeEventListener: () => {} }
globalThis.Image = class { set src(value) { this.value = value } }
after(() => {
  for (const [key, value] of Object.entries(originalGlobals)) {
    if (value === undefined) delete globalThis[key]
    else globalThis[key] = value
  }
})

function deferred() {
  let resolve, reject
  const promise = new Promise((yes, no) => { resolve = yes; reject = no })
  return { promise, resolve, reject }
}

function mediaDouble() {
  const playback = deferred()
  return vue.markRaw(Object.assign(new EventTarget(), {
    playback, muted: false, currentTime: 5, plays: 0, pauses: 0,
    play() { this.plays++; return playback.promise },
    pause() { this.pauses++ },
  }))
}

function setupComponent(name, t, savedState = {}, sharedStore = null) {
  const directory = name === 'App' ? '' : name === 'MailSettings' ? 'components/' : 'views/'
  const filename = fileURLToPath(new URL(`../src/${directory}${name}.vue`, import.meta.url))
  const { descriptor, errors } = parse(fs.readFileSync(filename, 'utf8'), { filename })
  assert.deepEqual(errors, [])
  const script = compileScript(descriptor, { id: name })
  const template = compileTemplate({ id: name, filename, source: descriptor.template.content,
    compilerOptions: { bindingMetadata: script.bindings } })
  assert.deepEqual(template.errors, [])
  const api = { subBatch: async () => ({status:'idle'}) }, mounted = [], cleanups = [], timers = new Map()
  let timerId = 0
  const store = sharedStore || vue.reactive({ tasks: [], subs: [], libraryState: savedState, libraryAuthorsCollapsed: false, homeState: {data:null,scrollTop:0},
    taskListState: {items:[],previous:[],q:'',status:'',cursor:''} })
  let taskListener
  const scope = vue.effectScope()
  const env = {
    mediaProfile, mediaUrl, itemLocation, segmentTime, createRecordingPlayback, resumeGalleryIndex, trackVideoPosition, MediaDetails: {}, MailSettings: {}, loginAccount, readAccountStatus,
    RecordingPlayer: {}, RecordingClock: {}, BackgroundStatus: {},
    ...vue, api, store, scanBadge, liveLabels, liveDuration, liveSize, taskAuthor, taskTitle, taskPlatform, taskContentTime, mergeTaskSummary, removeTaskSummary: () => {}, liveState: monitor => monitor?.runtime_status || monitor?.status, LiveStatus: {},
    setInterval: () => 0, clearInterval: () => {}, homeTime, homeThumbnail, nextScanLabel, livePresentation, recordingOutcome,
    toast: () => {}, upsertTaskSummary: () => {}, MaintenancePanel: {}, StartupScreen: {}, refreshSubs: async () => {}, connectWS: () => {}, refreshTasks: async () => {}, dismissToast: () => {},
    onTaskEvent: fn => { taskListener=fn; return () => {} }, onMounted: fn => mounted.push(fn),
    onBeforeUnmount: fn => cleanups.push(fn),
    useRoute: () => ({ query: {} }), useRouter: () => ({ replace: () => {} }),
    setTimeout: fn => { const id = ++timerId; timers.set(id, fn); return id },
    clearTimeout: id => timers.delete(id),
    buildLibraryRows, libraryBatchSize, visibleLibraryRows, mergeLibraryEntries, shouldLoadNextLibraryBatch, subscriptionHomepage, newerBatch, scanCoverageNotice, scanStatusText, applyDefaultVolume: () => {}, ContentText: {}, CalendarPlanFields: {}, IntervalPicker: {}, AppIcon: {}, PlatformLogo: {}, ActivityProgress: {}, MediaThumbnail: {}, Avatar: {}, SchedulePanel: {}, SubscriptionFilterPanel: {}, LiveRecordingPanel: {}, parseDownloadTags: value => ({tags: []}), downloadFilterLabel: () => '全部新内容',
  }
  const source = script.content.replace(/^import .*$/gm, '').replace('export default', 'return')
  const component = new Function(...Object.keys(env), source)(...Object.values(env))
  const state = scope.run(() => component.setup({}, { expose: () => {} }))
  let disposed = false
  function unmount() {
    if (disposed) return
    disposed = true
    cleanups.forEach(fn => fn())
    scope.stop()
    timers.clear()
  }
  t.after(unmount)
  return {
    state, api, store, timers, unmount, event: value => taskListener?.(value),
    async mount() { await Promise.all(mounted.map(fn => fn())); await vue.nextTick() },
    async runTimers() {
      const pending = [...timers.values()]
      timers.clear()
      pending.forEach(fn => fn())
      await vue.nextTick()
    },
  }
}

test('subscription detail switches within an author and opens only one author at a time', t => {
  const { state } = setupComponent('Subs', t)
  state.openPanel(1, 'schedule')
  state.openPanel(1, 'live')
  assert.equal(state.shownPanel(1, 'schedule'), false)
  assert.equal(state.visitedPanel(1, 'schedule'), true)
  assert.equal(state.shownPanel(1, 'live'), true)
  state.openPanel(2, 'tags')
  assert.equal(state.visitedPanel(1, 'live'), false)
  state.openPanel(2, 'tags')
  assert.equal(state.shownPanel(2, 'tags'), false)
})

test('live task cards follow the current list, filters and handoff to history', t => {
  const { state, store } = setupComponent('Tasks', t)
  store.activity = { recordings: [{ id:'example', sub_id:5, author:'测试博主', title:'本场直播', status:'recording' }] }
  assert.deepEqual(state.displayTasks.value.map(task => task.id), ['live-example'])
  state.query.value = '测试'
  assert.equal(state.displayTasks.value[0].author_avatar_url, '/api/subs/5/avatar')
  state.query.value = '无关'
  assert.equal(state.displayTasks.value.length, 0)
  state.query.value = ''
  for (const [field, value, reset] of [['scope','deleted','current'], ['status','success',''], ['cursor','next','']]) {
    state[field].value = value
    assert.equal(state.displayTasks.value.length, 0)
    state[field].value = reset
  }
  state.tasks.value = [{id:'live-example', status:'success'}]
  assert.deepEqual(state.displayTasks.value.map(task => task.status), ['success'])
  assert.equal(recordingOutcome({status:'interrupted', reason:'network'}), '录制连接中断')
  assert.equal(recordingOutcome({status:'interrupted', reason:'end_unconfirmed'}), '下播状态待确认')
  assert.equal(recordingOutcome({status:'completed', reason:'offline'}), '下播后结束')
  const monitor = {status:'offline',checked_at:'2026-12-11T14:02Z',
    record:{id:'last',status:'interrupted',finished_at:'2026-12-11T14:00Z'}}
  assert.equal(laterOfflineCheck({id:'older'},monitor),'')
  assert.equal(laterOfflineCheck({id:'collection',parts:[{id:'last'}]},monitor),monitor.checked_at)
  assert.equal(laterOfflineCheck({id:'last'},{...monitor,checked_at:'2026-12-11T13:59Z'}),'')
})

function gallery() {
  return { root_id: 'test-root', rel_dir: 'author/date', gallery: [
    { live: true, type: 'video', rel: 'one.mov', poster: 'one.jpg' },
    { live: true, type: 'video', rel: 'two.mov', poster: 'two.jpg' },
  ] }
}

function collectionGallery() {
  return { id:'collection-anchor',root_id:'test-root',rel_dir:'author/first',collection:{part_count:2},gallery:[
    {id:'first',type:'video',rel:'recording.mp4',source_entry_id:'first-entry',root_id:'test-root',rel_dir:'author/first'},
    {id:'second',type:'video',rel:'recording.mp4',source_entry_id:'second-entry',root_id:'test-root',rel_dir:'author/second'},
  ] }
}

test('the active video follows stage resizes and releases its observer when replaced or closed', async t => {
  const observers = []
  const previous = globalThis.ResizeObserver
  globalThis.ResizeObserver = class {
    constructor(notify) { this.notify = notify; observers.push(this) }
    observe(target) { this.target = target }
    disconnect() { this.target = null }
  }
  t.after(() => {
    if (previous === undefined) delete globalThis.ResizeObserver
    else globalThis.ResizeObserver = previous
  })
  const { state, unmount } = setupComponent('Library', t)
  for (const [index, ref] of [state.segmentVideo, state.liveVideo].entries()) {
    const properties = new Map()
    const video = Object.assign(mediaDouble(), {
      parentElement: {}, style: { setProperty: (key, value) => properties.set(key, value) },
    })
    state.segmentVideo.value = null
    ref.value = video
    await vue.nextTick()
    assert.equal(observers[index].target, video.parentElement)
    if (index) assert.equal(observers[index - 1].target, null)
    for (const height of [682.5, 382]) {
      observers[index].notify([{ contentRect: { height } }])
      assert.equal(properties.get('--video-stage-height'), `${height}px`)
    }
  }
  unmount()
  assert.equal(observers.at(-1).target, null)
})

test('a collection advances only on ended, uses the next source and preserves player preferences',async t=>{
  const {state}=setupComponent('Library',t)
  state.gallery.value=collectionGallery()
  const first=mediaDouble(),second=mediaDouble()
  first.volume=.24;first.muted=false;first.playbackRate=1.25
  state.segmentVideo.value=first
  const advancing=state.continueCollection({target:first})
  state.segmentVideo.value=second
  second.playback.resolve()
  await advancing
  assert.equal(state.galleryIndex.value,1)
  assert.equal(second.plays,1)
  assert.equal(second.volume,.24)
  assert.equal(second.playbackRate,1.25)
  assert.equal(state.currentLocation.value.id,'second-entry')
  assert.match(state.mediaUrl(state.currentLocation.value,state.currentItem.value.rel),/author\/second\/recording.mp4$/)
  await state.continueCollection({target:second})
  assert.equal(state.galleryIndex.value,1)
  assert.equal(second.plays,1)
})

test('collection file operations target the selected source and closing cancels delayed continuation',async t=>{
  const {state,api}=setupComponent('Library',t)
  state.gallery.value=collectionGallery();state.selectMedia(1)
  let opened
  api.libraryOpen=async (...args)=>{opened=args;return {ok:true}}
  await state.openCurrentFile('default')
  assert.deepEqual(opened,['second-entry','recording.mp4','default'])
  state.selectMedia(0)
  const first=mediaDouble(),second=mediaDouble();first.volume=.5;first.playbackRate=1
  state.segmentVideo.value=first
  const advancing=state.continueCollection({target:first})
  state.closeGallery();state.segmentVideo.value=second
  await advancing
  assert.equal(second.plays,0)
})

test('ordinary video galleries do not automatically play unrelated items',async t=>{
  const {state}=setupComponent('Library',t)
  const entry=collectionGallery();delete entry.collection
  state.gallery.value=entry
  const first=mediaDouble();state.segmentVideo.value=first
  await state.continueCollection({target:first})
  assert.equal(state.galleryIndex.value,0)
})

test('closing pauses the movie immediately while the visual dismissal can still be running', t => {
  const { state } = setupComponent('Library', t)
  state.gallery.value = collectionGallery()
  const video = mediaDouble()
  state.segmentVideo.value = video
  state.closeGallery()
  assert.equal(video.pauses, 1)
  assert.equal(state.gallery.value, null)
  const leaving = { setAttribute(name, value) { this[name] = value } }
  state.deactivateViewer(leaving)
  assert.equal(leaving.inert, true)
  assert.equal(leaving['aria-hidden'], 'true')
})

test('native player arrow keys seek without switching gallery, and hidden details do not trap focus', t => {
  const { state } = setupComponent('Library', t)
  state.gallery.value = gallery()
  let prevented = false
  const event = { key: 'ArrowRight', preventDefault() { prevented = true }, target: { closest: () => ({}) } }
  state.onKey(event)
  assert.equal(state.galleryIndex.value, 0)
  assert.equal(prevented, false)
  event.target = { closest: () => null }
  state.onKey(event)
  assert.equal(state.galleryIndex.value, 1)
  assert.equal(prevented, true)
  const visible = { getClientRects: () => [{}] }, hidden = { getClientRects: () => [] }
  state.viewerEl.value = vue.markRaw({ querySelectorAll: () => [visible, hidden] })
  assert.deepEqual(state.viewerControls(), [visible])
})

test('startup repair saves immediately and rereads the persisted registration', async t => {
  const { state, api } = setupComponent('Settings', t)
  let saved = { enabled: true, available: true, supported: true, method: 'legacy_run', matches_current: false }
  api.startupSettings = async () => ({ ...saved })
  api.saveStartup = async enabled => {
    saved = { ...saved, enabled, method: enabled ? 'shortcut' : null, matches_current: enabled }
    return { ...saved }
  }
  await state.loadStartup()
  assert.equal(state.startup.value.matches_current, false)
  await state.changeStartup(true)
  assert.equal(state.startup.value.method, 'shortcut')
  await state.loadStartup()
  assert.equal(state.startup.value.enabled, true)
  assert.equal(state.startup.value.matches_current, true)
  const checkbox = { checked: false }
  await state.toggleStartup({ target: checkbox })
  assert.equal(state.startup.value.enabled, false)
  await state.loadStartup()
  assert.equal(state.startup.value.enabled, false)
})

test('startup save prevents duplicate requests and retains last known state on failure', async t => {
  const { state, api } = setupComponent('Settings', t)
  state.startup.value = { enabled: false, available: true, supported: true }
  const request = deferred()
  let saves = 0
  api.saveStartup = () => { saves++; return request.promise }
  const checkbox = { checked: true }
  const saving = state.toggleStartup({ target: checkbox })
  assert.equal(checkbox.checked, false)
  assert.equal(state.startupSaving.value, true)
  await state.changeStartup(true)
  assert.equal(saves, 1)
  request.reject(new Error('startup folder is read-only'))
  await saving
  assert.equal(state.startup.value.enabled, false)
  assert.match(state.startupError.value, /read-only/)
  assert.equal(state.startupSaving.value, false)
})

test('a Windows-disabled shortcut stays unchecked until the system switch is read back as enabled', async t => {
  const { state, api } = setupComponent('Settings', t)
  let enabled = false
  api.startupSettings = async () => ({ supported:true, available:true, method:'shortcut', matches_current:true, enabled,
    message:enabled ? '已核验' : 'Windows 已禁用此启动项' })
  api.saveStartup = async value => { enabled = value }
  await state.loadStartup()
  assert.equal(state.startupChecked.value, false)
  assert.match(state.startup.value.message, /已禁用/)
  await state.toggleStartup({ target:{checked:true} })
  assert.equal(state.startupChecked.value, true)
  enabled = false
  await state.loadStartup()
  assert.equal(state.startupChecked.value, false)
})

test('collapsed library controls preserve filters without fetching date choices', async t => {
  const { state, api } = setupComponent('Library', t)
  let requests = 0
  api.libraryAuthors = async () => { requests++; return { items: [], total: 0 } }
  api.libraryDates = async () => { requests++; return { items: [] } }
  state.rootId.value = 'test-root'
  assert.equal(state.filtersOpen.value, false)
  await state.loadAuxiliary()
  assert.equal(requests, 0)
  state.filtersOpen.value = true
  await state.loadAuxiliary()
  assert.equal(requests, 1)
  state.query.value = 'saved search'
  state.platform.value = 'weibo'
  state.dateFrom.value = '2026-01-01'
  state.filtersOpen.value = false
  await vue.nextTick()
  await state.loadAuxiliary()
  assert.equal(requests, 1)
  assert.equal(state.query.value, 'saved search')
  assert.equal(state.platform.value, 'weibo')
  assert.equal(state.dateFrom.value, '2026-01-01')
  assert.match(state.filterSummary.value, /saved search/)
})

test('opening date filters while the author list loads populates the month choices', async t => {
  const { state, api, mount } = setupComponent('Library', t)
  const started = deferred(), authors = deferred()
  api.libraryRoots = async () => ({ items: [{ id: 'root' }], default_root_id: 'root' })
  api.libraryEntries = async () => ({ items: [], total: 0, next_cursor: null })
  api.libraryAuthors = () => { started.resolve(); return authors.promise }
  api.libraryDates = async () => ({ items: [{ date: '2026-01', count: 3 }] })
  api.libraryScans = async () => ({ items: [] })
  const mounting = mount()
  await started.promise
  state.filtersOpen.value = true
  await vue.nextTick()
  authors.resolve({ items: [], total: 0 })
  await mounting
  assert.deepEqual(state.dates.value, [{ date: '2026-01', count: 3 }])
})

test('toolbar shows only active filters and clearing them preserves the chosen library and author', t => {
  const { state } = setupComponent('Library', t, { rootId:'selected-root' })
  state.roots.value = [{id:'selected-root',label:'迁移媒体库'}]
  assert.equal(state.filterSummary.value, '')
  assert.equal(state.filterCount.value, 0)
  state.author.value='Selected author'
  state.query.value='saved search'; state.platform.value='weibo'; state.mediaType.value='image'
  state.status.value='partial'; state.dateFrom.value='2026-01-01'; state.dateTo.value='2026-02-01'; state.sort.value='asc'
  assert.equal(state.filterCount.value, 6)
  state.clearFilters()
  assert.equal(state.filterCount.value, 0)
  assert.equal(state.filterSummary.value, '作者：Selected author')
  assert.equal(state.rootId.value, 'selected-root')
  assert.equal(state.author.value, 'Selected author')
  assert.deepEqual([state.query.value,state.platform.value,state.mediaType.value,state.status.value,state.dateFrom.value,state.dateTo.value],['','','','','',''])
})

test('Live cards only play paired present media and stale playback failure cannot stop the next card', async t => {
  const { state, api } = setupComponent('Library', t)
  api.libraryEntry = () => assert.fail('Card hover must not fetch entry details')
  for (const [entry, pointerType] of [
    [{ id: 'missing', availability: 'missing', cover_live_rel: 'one.mov' }, 'mouse'],
    [{ id: 'unpaired', availability: 'present' }, 'mouse'],
    [{ id: 'touch', availability: 'present', cover_live_rel: 'one.mov' }, 'touch'],
  ]) {
    await state.hoverCardLive(entry, { pointerType })
    assert.equal(state.cardLiveId.value, null)
  }
  const first = mediaDouble(), second = mediaDouble()
  const firstPlay = state.hoverCardLive({ id: 'one', cover_live_rel: 'one.mov' }, { pointerType: 'mouse' })
  state.setCardVideo(first, 'one')
  await vue.nextTick()
  assert.equal(first.plays, 1)
  assert.equal(first.muted, true)
  const secondPlay = state.hoverCardLive({ id: 'two', cover_live_rel: 'two.mov' }, { pointerType: 'mouse' })
  state.setCardVideo(second, 'two')
  state.setCardVideo(null, 'one') // Old DOM ref cleanup can arrive after the new ref.
  await vue.nextTick()
  assert.equal(first.pauses, 1)
  assert.equal(first.currentTime, 0)
  assert.equal(second.plays, 1)
  state.stopCardLive('one')
  first.playback.reject(new Error('late play rejection'))
  await firstPlay
  assert.equal(state.cardLiveId.value, 'two')
  assert.equal(state.cardLiveVideo.value, second)
  assert.equal(second.pauses, 0)
  state.stopCardLive('two')
  assert.equal(second.pauses, 1)
  assert.equal(state.cardLiveVideo.value, null)
  second.playback.resolve()
  await secondPlay
  assert.equal(state.cardLiveId.value, null)
})

test('current Live card playback failure falls back to its static cover', async t => {
  const { state } = setupComponent('Library', t)
  const video = mediaDouble()
  const playback = state.hoverCardLive({ id: 'one', cover_live_rel: 'one.mov' }, { pointerType: 'mouse' })
  state.setCardVideo(video, 'one')
  await vue.nextTick()
  video.playback.reject(new Error('unsupported video'))
  await playback
  assert.equal(state.cardLiveId.value, null)
  assert.equal(state.cardLiveVideo.value, null)
  assert.equal(video.pauses, 1)
})

test('viewer hover is muted, touch requires explicit play, and leaving stops playback', async t => {
  const { state } = setupComponent('Library', t)
  state.gallery.value = gallery()
  const video = mediaDouble()
  state.liveVideo.value = video
  state.hoverLive({ pointerType: 'touch' })
  await vue.nextTick()
  assert.equal(video.plays, 0)
  state.hoverLive({ pointerType: 'mouse' })
  await vue.nextTick()
  assert.equal(video.plays, 1)
  assert.equal(video.muted, true)
  state.leaveLive({ pointerType: 'mouse' })
  assert.equal(state.livePlaying.value, false)
  assert.equal(video.pauses, 1)
  assert.equal(video.currentTime, 0)
  video.playback.resolve()
  await vue.nextTick()
  const manualVideo = mediaDouble()
  state.liveVideo.value = manualVideo
  state.toggleLive() // The shared touch/keyboard button handler.
  await vue.nextTick()
  state.leaveLive({ pointerType: 'touch' })
  assert.equal(state.livePlaying.value, true)
  assert.equal(manualVideo.plays, 1)
  state.toggleLive()
  assert.equal(state.livePlaying.value, false)
  assert.equal(manualVideo.pauses, 1)
  manualVideo.playback.resolve()
})

test('changing or destroying the viewer cancels old playback without affecting a new item', async t => {
  const { state, unmount } = setupComponent('Library', t)
  state.gallery.value = gallery()
  const first = mediaDouble(), second = mediaDouble()
  state.liveVideo.value = first
  const firstPlay = state.startLive()
  await vue.nextTick()
  state.navigateMedia(1)
  assert.equal(first.pauses, 1)
  assert.equal(state.livePlaying.value, false)
  state.liveVideo.value = second
  const secondPlay = state.startLive()
  await vue.nextTick()
  first.playback.reject(new Error('stale decoder rejection'))
  await firstPlay
  assert.equal(state.livePlaying.value, true)
  assert.equal(second.pauses, 0)
  assert.equal(state.mediaError.value, '')
  state.closeGallery()
  assert.equal(second.pauses, 1)
  assert.equal(state.gallery.value, null)
  second.playback.reject(new Error('closed decoder rejection'))
  await secondPlay
  assert.equal(state.mediaError.value, '')
  state.gallery.value = gallery()
  const last = mediaDouble()
  state.liveVideo.value = last
  const lastPlay = state.startLive()
  await vue.nextTick()
  unmount()
  assert.equal(last.pauses, 1)
  assert.equal(state.livePlaying.value, false)
  last.playback.reject(new Error('unmounted decoder rejection'))
  await lastPlay
  assert.equal(state.mediaError.value, '')
})

test('folding subscription creation cancels debounce and in-flight search while retaining drafts', async t => {
  const { state, api, timers, runTimers } = setupComponent('Subs', t)
  let searchCount = 0, localCount = 0, signal
  const response = deferred()
  api.localAuthors = async () => { localCount++; return [] }
  api.searchBlogger = async (_platform, _query, searchSignal) => {
    searchCount++; signal = searchSignal; return response.promise
  }
  assert.equal(state.addOpen.value, false)
  assert.equal(state.filtersOpen.value, false)
  state.form.nickname = 'saved draft'
  await vue.nextTick()
  await runTimers()
  assert.equal(searchCount, 0)
  assert.equal(localCount, 0)
  state.addOpen.value = true
  await vue.nextTick()
  assert.equal(localCount, 1)
  assert.equal(searchCount, 0)
  state.form.nickname = 'new draft'
  await vue.nextTick()
  assert.equal(timers.size, 1)
  state.form.blogger_id = 'saved-id'
  state.addOpen.value = false
  await vue.nextTick()
  await runTimers()
  assert.equal(searchCount, 0)
  assert.equal(state.form.blogger_id, 'saved-id')
  state.addOpen.value = true
  await vue.nextTick()
  state.form.nickname = 'searching draft'
  await vue.nextTick()
  await runTimers()
  assert.equal(searchCount, 1)
  state.addOpen.value = false
  await vue.nextTick()
  assert.equal(signal.aborted, true)
  response.resolve({ results: [{ nickname: 'late response' }] })
  await vue.nextTick()
  await vue.nextTick()
  assert.deepEqual(state.onlineResults.value, [])
  assert.equal(state.searchOpen.value, false)
  state.addOpen.value = true
  await vue.nextTick()
  await runTimers()
  assert.equal(searchCount, 1)
  assert.equal(state.form.nickname, 'searching draft')
  state.filtersOpen.value = true
  state.listQuery.value = 'saved local filter'
  state.listPlatform.value = 'weibo'
  state.filtersOpen.value = false
  assert.equal(state.listQuery.value, 'saved local filter')
  assert.equal(state.listPlatform.value, 'weibo')
})

test('both platform logins live at the top of Settings and are absent from subscriptions', async t => {
  const settings = fs.readFileSync(new URL('../src/views/Settings.vue', import.meta.url), 'utf8')
  const top = parse(settings).descriptor.template.content.split('<template v-if="settings">')[0]
  assert.match(top, /id="platform-accounts"/)
  assert.match(top, /@click="loginAccount\(account.platform\)"/)
  const { state } = setupComponent('Settings', t)
  assert.deepEqual(state.accounts.map(a => a.platform), ['douyin', 'weibo'])
  const subs = fs.readFileSync(new URL('../src/views/Subs.vue', import.meta.url), 'utf8')
  assert.doesNotMatch(subs, /platform-accounts|登录微博|登录抖音|WeiboLoginButton|loginAccount\(|loginDouyin\(/)
})

test('saved-state reads never launch login or overwrite a newer explicit account confirmation', async t => {
  t.after(() => {
    for (const item of [...accountStore.toasts]) dismissToast(item.id)
    accountStore.accountLogin.weibo.saved = false
    accountStore.accountLogin.douyin.saved = false
    accountStore.accountLogin.douyin.limited = false
  })
  const stale = deferred(), windowResult = deferred()
  t.mock.method(accountApi, 'accountStatus', () => stale.promise)
  const wb = t.mock.method(accountApi, 'loginWeibo', () => windowResult.promise)
  const dy = t.mock.method(accountApi, 'loginDouyin', async () => ({ok:true, logged_in:true}))
  const oldStatus = readAccountStatus()
  assert.equal(wb.mock.callCount(), 0)
  const pending = loginAccount('weibo')
  assert.equal(await loginAccount('douyin'), false)
  assert.equal(await loginAccount('weibo'), false)
  assert.equal(dy.mock.callCount(), 0)
  assert.equal(wb.mock.callCount(), 1)
  windowResult.resolve({ ok:true, logged_in:true })
  assert.equal(await pending, true)
  stale.resolve({items:{weibo:{saved:false,status:'signed_out'},douyin:{saved:true,limited:true,status:'unknown'}}})
  await oldStatus
  assert.equal(accountStore.accountLogin.weibo.saved, true)
  assert.equal(accountStore.accountLogin.douyin.limited, true)
  assert.equal(accountStore.accountLogin.douyin.status, 'unknown')
  assert.equal(accountStore.accountLogin.pending, '')
  assert.equal(await loginAccount('douyin'), true)
  assert.equal(accountStore.accountLogin.douyin.limited, false)
})

test('closing either login window allows retry and preserves any previously saved login', async t => {
  t.after(() => {
    for (const item of [...accountStore.toasts]) dismissToast(item.id)
    accountStore.accountLogin.weibo.saved = false
    accountStore.accountLogin.douyin.saved = false
  })
  for (const [platform, method, hadSession] of [['weibo','loginWeibo',true], ['douyin','loginDouyin',false]]) {
    accountStore.accountLogin[platform].saved = hadSession
    const request = t.mock.method(accountApi, method, async () => ({ok:false}))
    assert.equal(await loginAccount(platform), false)
    assert.equal(accountStore.accountLogin[platform].saved, hadSession)
    assert.equal(accountStore.accountLogin.pending, '')
    request.mock.mockImplementation(async () => ({ok:true, logged_in:true}))
    assert.equal(await loginAccount(platform), true)
  }
})

test('login alerts save independently, keep the existing credential and ignore a stale refresh', async t => {
  const {state, api} = setupComponent('MailSettings', t)
  const original = {sender:'sender@qq.com', recipient:'target@qq.com', has_code:true,
    enabled:true, login_enabled:false, supported:true, active:0, recent:[]}
  api.mailSettings = async () => original
  await state.load()
  assert.equal(state.changed.value, false)
  assert.equal(state.needsCode.value, false)
  const old = deferred()
  api.mailSettings = () => old.promise
  const refresh = state.refresh()
  state.fields.login_enabled = true
  assert.equal(state.changed.value, true)
  api.saveMail = async payload => {
    assert.deepEqual(payload, {sender:original.sender, recipient:original.recipient, code:'', enabled:true, login_enabled:true})
    return {...original, login_enabled:true}
  }
  await state.save()
  old.resolve(original)
  await refresh
  assert.equal(state.changed.value, false)
  assert.match(state.summary.value, /录播完成提醒.*登录失效提醒/)
})

test('settings performs only the explicit lightweight checks and prevents repeated submissions', async t => {
  const { state, api } = setupComponent('Settings', t)
  const pending = deferred()
  let calls = 0
  api.checkSites = async () => { calls++; return pending.promise }
  api.diagnostics = api.checkBrowser = api.checkDownload = () => assert.fail('Unrelated diagnostics must not run')
  const request = state.diagnose()
  await state.diagnose()
  assert.equal(calls, 1)
  assert.equal(state.busy.value, 'checks')
  const checks = [{id:'douyin_login',status:'passed'}, {id:'douyin_website',status:'failed'}, {id:'weibo_website',status:'passed'}]
  pending.resolve({ checks })
  await request
  assert.deepEqual(state.checks.value, checks)
  assert.equal(state.busy.value, '')
})

test('settings directory selection previews and rechecks the folder before it can be saved', async t => {
  const { state, api } = setupComponent('Settings', t)
  state.settings.value = { database: { directory:'/current', next_directory:'/current', restart_required:false } }
  await state.editDirectory()
  state.directory.value = '/new'
  const actions = []
  api.previewDatabase = async directory => { actions.push(['preview', directory]); return { directory, kind:'new' } }
  api.selectDatabase = async (directory, kind) => { actions.push(['select', directory, kind]); return {directory, restart_required:true} }
  await state.saveDirectory()
  assert.deepEqual(actions, [])
  await state.inspectDirectory()
  await state.saveDirectory()
  assert.deepEqual(actions, [['preview', '/new'], ['select', '/new', 'new']])
  assert.equal(state.settings.value.database.directory, '/current')
  assert.equal(state.settings.value.database.next_directory, '/new')
  assert.equal(state.settings.value.database.restart_required, true)
  await state.editDirectory()
  api.previewDatabase = async () => { throw Error('文件夹不存在') }
  await state.inspectDirectory()
  assert.equal(state.preview.value, null)
  assert.match(state.directoryError.value, /不存在/)
})

test('a startup checkbox only shows enabled after Windows confirms the current registration', async t => {
  const { state, api } = setupComponent('Settings', t)
  api.saveStartup = async () => ({ enabled:true, matches_current:true })
  api.startupSettings = async () => ({ enabled:true, matches_current:false, supported:true, available:true })
  await state.changeStartup(true)
  assert.equal(state.startupChecked.value, false)
  assert.match(state.startupError.value, /不一致/)
})

test('continuous library loading appends batches, deduplicates, and preserves items for retry', async t => {
  const { state, api } = setupComponent('Library', t)
  state.rootId.value = 'test-root'
  const requests = []
  api.libraryEntries = async params => { requests.push(params); return { items: [{ id: 'a' }, { id: 'b' }], total: 4, next_cursor: 'next' } }
  await state.loadEntries()
  assert.equal(requests[0].cursor, '')
  assert.equal(requests[0].page_size, 60)
  api.libraryEntries = async params => { requests.push(params); throw new Error('offline') }
  await state.loadEntries({ append: true })
  assert.deepEqual(state.entries.value.map(item => item.id), ['a', 'b'])
  assert.equal(state.nextCursor.value, 'next')
  assert.equal(state.error.value, 'offline')
  api.libraryEntries = async params => { requests.push(params); return { items: [{ id: 'b', updated: true }, { id: 'c' }, { id: 'd' }], total: 4, next_cursor: null } }
  await state.loadEntries({ append: true })
  assert.equal(requests.at(-1).cursor, 'next')
  assert.deepEqual(state.entries.value.map(item => item.id), ['a', 'b', 'c', 'd'])
  assert.equal(state.entries.value[1].updated, true)
  assert.equal(state.hasMore.value, false)
})

test('a late previous author batch cannot overwrite a new author selection', async t => {
  const { state, api } = setupComponent('Library', t)
  state.rootId.value = 'test-root'
  const old = deferred(), latest = deferred(), requests = []
  api.libraryEntries = params => { requests.push(params); return requests.length === 1 ? old.promise : latest.promise }
  state.author.value = 'one'
  const first = state.loadEntries()
  state.author.value = 'two'
  const second = state.loadEntries()
  assert.equal(requests[0].signal.aborted, true)
  latest.resolve({ items: [{ id: 'two' }], total: 1, next_cursor: null })
  await second
  old.resolve({ items: [{ id: 'one' }], total: 1, next_cursor: 'stale' })
  await first
  assert.deepEqual(state.entries.value.map(item => item.id), ['two'])
  assert.equal(state.nextCursor.value, null)
})

test('author list remains independent of collapsed search and appends without duplicate names', async t => {
  const { state, api } = setupComponent('Library', t)
  state.rootId.value = 'test-root'
  api.libraryAuthors = async params => ({ items: params.page === 1 ? [{ name: 'A', count: 2 }] : [{ name: 'A', count: 2 }, { name: 'B', count: 1 }], total: 2 })
  await state.loadAuthors()
  await state.loadAuthors({ append: true })
  assert.deepEqual(state.authors.value.map(item => item.name), ['A', 'B'])
  state.selectAuthor('B')
  assert.equal(state.filters().author, 'B')
  assert.equal(state.filtersOpen.value, false)
})

test('the first library batch stays bounded until scrolling reaches its calculated end', async t => {
  const { state, api } = setupComponent('Library', t)
  let calls = 0
  state.rootId.value = 'test-root'
  await vue.nextTick()
  state.contentEl = { removeEventListener: () => {}, scrollTop: 0, getBoundingClientRect: () => ({ top: 0, bottom: 20000 }), clientHeight: 960 }
  state.gridEl.value = { getBoundingClientRect: () => ({ width: 834, top: 340, bottom: 340 }) }
  window.innerHeight = 960
  state.ready = true
  api.libraryEntries = async () => {
    calls++
    return { items: Array.from({ length: 60 }, (_, index) => ({ id: String(index), sort_at: '2026-10-13' })), total: 100000, next_cursor: 'next' }
  }
  await state.loadEntries()
  for (let count = 0; count < 5; count++) state.maybeLoadMore()
  assert.equal(calls, 1)
  state.contentEl.scrollTop = 100
  state.maybeLoadMore()
  assert.equal(calls, 1)
  const height = state.virtualLayout.value.height
  state.gridEl.value = { getBoundingClientRect: () => ({ width: 834, top: 1000 - height, bottom: 1000 }) }
  state.contentEl.getBoundingClientRect = () => ({ top: 0, bottom: 960 })
  api.libraryEntries = async () => { calls++; return { items: [{ id: 'last' }], total: 61, next_cursor: null } }
  state.maybeLoadMore()
  await vue.nextTick()
  assert.equal(calls, 2)
})

test('leaving during the author debounce cannot restore old entries under a new filter', async t => {
  const original = setupComponent('Library', t)
  original.state.rootId.value = 'test-root'
  original.state.author.value = 'first-author'
  await vue.nextTick()
  original.api.libraryEntries = async () => ({ items: [{ id: 'old-entry' }], total: 5, next_cursor: 'old-cursor' })
  await original.state.loadEntries()
  original.state.ready = true
  original.state.author.value = 'second-author'
  await vue.nextTick()
  assert.ok(original.timers.size > 0, 'the 300ms reload is still pending')
  original.unmount()
  assert.equal(original.store.libraryState.author, 'second-author')
  assert.deepEqual(original.store.libraryState.entries, [])
  assert.equal(original.store.libraryState.nextCursor, null)
  assert.equal(original.store.libraryState.scrollTop, 0)

  const restored = setupComponent('Library', t, original.store.libraryState)
  const requests = []
  restored.api.libraryRoots = async () => ({ items: [{ id: 'test-root' }], default_root_id: 'test-root' })
  restored.api.libraryEntries = async params => { requests.push(params); return { items: [{ id: 'new-entry' }], total: 1, next_cursor: null } }
  restored.api.libraryAuthors = async () => ({ items: [], total: 0 })
  restored.api.libraryScans = async () => ({ items: [] })
  await restored.mount()
  assert.equal(requests.length, 1)
  assert.equal(requests[0].author, 'second-author')
  assert.equal(requests[0].cursor, '')
  assert.deepEqual(restored.state.entries.value.map(item => item.id), ['new-entry'])
})

test('matching cached entries are restored without a first-page refresh', async t => {
  const original = setupComponent('Library', t)
  original.state.rootId.value = 'test-root'
  await vue.nextTick()
  original.api.libraryEntries = async () => ({ items: [{ id: 'saved-entry' }], total: 2, next_cursor: 'saved-cursor' })
  await original.state.loadEntries()
  original.unmount()
  const restored = setupComponent('Library', t, original.store.libraryState)
  restored.api.libraryRoots = async () => ({ items: [{ id: 'test-root' }] })
  restored.api.libraryEntries = () => assert.fail('valid saved entries must retain their continuous position')
  restored.api.libraryAuthors = async () => ({ items: [], total: 0 })
  restored.api.libraryScans = async () => ({ items: [] })
  await restored.mount()
  assert.deepEqual(restored.state.entries.value.map(item => item.id), ['saved-entry'])
  assert.equal(restored.state.nextCursor.value, 'saved-cursor')
})

test('collection updates invalidate cached cards without interrupting playback or accepting a stale response', async t => {
  const original=setupComponent('Library',t)
  original.state.rootId.value='test-root'
  await vue.nextTick()
  original.api.libraryEntries=async()=>({items:[{id:'old-segment'}],total:1,next_cursor:null})
  await original.state.loadEntries()
  original.state.gallery.value=collectionGallery()
  const response=deferred()
  original.api.libraryEntries=()=>response.promise
  const loading=original.state.loadEntries()
  original.store.libraryRevision=1
  original.event({type:'library_updated'})
  response.resolve({items:[{id:'old-segment'}],total:1,next_cursor:null})
  await loading
  assert.equal(original.state.changed.value,true)
  assert.equal(original.state.gallery.value.id,'collection-anchor')
  original.unmount()
  assert.deepEqual(original.store.libraryState.entries,[])
})

test('returning after a background collection update reloads the saved library snapshot', async t => {
  const original=setupComponent('Library',t)
  original.state.rootId.value='test-root'
  await vue.nextTick()
  original.api.libraryEntries=async()=>({items:[{id:'old-segment'}],total:1,next_cursor:null})
  await original.state.loadEntries()
  original.unmount()
  original.store.libraryRevision=1
  const restored=setupComponent('Library',t,{},original.store)
  let requests=0
  restored.api.libraryRoots=async()=>({items:[{id:'test-root'}]})
  restored.api.libraryEntries=async()=>{requests++;return {items:[{id:'collection-anchor'}],total:1,next_cursor:null}}
  restored.api.libraryAuthors=async()=>({items:[],total:0})
  restored.api.libraryScans=async()=>({items:[]})
  await restored.mount()
  assert.equal(requests,1)
  assert.deepEqual(restored.state.entries.value.map(item=>item.id),['collection-anchor'])
})

test('expanding a small library viewport tops up once without following an unfilled cursor chain', async t => {
  const { state, api } = setupComponent('Library', t)
  const previousSize = [window.innerWidth, window.innerHeight]
  t.after(() => { [window.innerWidth, window.innerHeight] = previousSize })
  let width = 834, height = 960
  window.innerWidth = 1366; window.innerHeight = height
  state.rootId.value = 'test-root'
  await vue.nextTick()
  state.contentEl = { removeEventListener: () => {}, scrollTop: 0,
    get clientHeight() { return height }, getBoundingClientRect: () => ({ top: 0, bottom: height }) }
  state.gridEl.value = { getBoundingClientRect: () => ({ width, top: 160, bottom: 160 + state.virtualLayout.value.height }) }
  state.updateViewport()
  const items = Array.from({ length: 60 }, (_, index) => ({ id: String(index), sort_at: '2026-10-13' }))
  const requests = [], refill = deferred()
  api.libraryEntries = params => {
    requests.push(params)
    return requests.length === 1
      ? Promise.resolve({ items, total: 100000, next_cursor: 'after-small-screen' })
      : refill.promise
  }
  await state.loadEntries()
  state.ready = true
  state.maybeLoadMore()
  assert.equal(requests.length, 1)
  assert.equal(requests[0].page_size, 60)

  width = 3260; height = 2160
  window.innerWidth = 3840; window.innerHeight = height
  state.updateViewport()
  assert.ok(state.virtualLayout.value.height + 160 < height, 'the previous 60 items no longer fill the larger viewport')
  state.maybeLoadMore()
  for (let resize = 0; resize < 5; resize++) { state.updateViewport(); state.maybeLoadMore() }
  assert.equal(requests.length, 2, 'repeated resize callbacks share one in-flight request')
  assert.equal(requests[1].cursor, 'after-small-screen')
  assert.ok(requests[1].page_size > 60 && requests[1].page_size <= 100)

  // Even a stale/overlapping response that contributes no new cards must not
  // make a stationary viewport automatically exhaust an arbitrary cursor chain.
  refill.resolve({ items: items.slice(0, 3), total: 100000, next_cursor: 'still-more' })
  for (let flush = 0; flush < 6; flush++) await vue.nextTick()
  for (let resize = 0; resize < 5; resize++) { state.updateViewport(); state.maybeLoadMore() }
  assert.equal(requests.length, 2)
  assert.equal(state.entries.value.length, 60)
  assert.equal(state.nextCursor.value, 'still-more')
  assert.equal(state.contentEl.scrollTop, 0)
})

test('a 60-item cache restored on a larger screen gets one bounded continuation instead of a first-page reload', async t => {
  const original = setupComponent('Library', t)
  original.state.rootId.value = 'test-root'
  await vue.nextTick()
  const items = Array.from({ length: 60 }, (_, index) => ({ id: String(index), sort_at: '2026-10-13' }))
  original.api.libraryEntries = async () => ({ items, total: 100000, next_cursor: 'cached-cursor' })
  await original.state.loadEntries()
  original.unmount()

  const restored = setupComponent('Library', t, original.store.libraryState)
  const previousSize = [window.innerWidth, window.innerHeight]
  const previousQuery = document.querySelector
  t.after(() => { [window.innerWidth, window.innerHeight] = previousSize; document.querySelector = previousQuery })
  window.innerWidth = 3840; window.innerHeight = 2160
  const content = { addEventListener: () => {}, removeEventListener: () => {}, scrollTop: 0,
    clientHeight: 2160, getBoundingClientRect: () => ({ top: 0, bottom: 2160 }) }
  document.querySelector = selector => selector === '.content' ? content : null
  restored.state.gridEl.value = { getBoundingClientRect: () => ({ width: 3260, top: 160, bottom: 160 + restored.state.virtualLayout.value.height }) }
  const requests = []
  restored.api.libraryRoots = async () => ({ items: [{ id: 'test-root' }] })
  restored.api.libraryAuthors = async () => ({ items: [], total: 0 })
  restored.api.libraryScans = async () => ({ items: [] })
  restored.api.libraryEntries = async params => {
    requests.push(params)
    return { items: items.slice(0, 2), total: 100000, next_cursor: 'after-cached-cursor' }
  }
  await restored.mount()
  for (let flush = 0; flush < 6; flush++) await vue.nextTick()
  for (let resize = 0; resize < 5; resize++) restored.state.maybeLoadMore()
  assert.equal(requests.length, 1)
  assert.equal(requests[0].cursor, 'cached-cursor')
  assert.ok(requests[0].page_size > 60 && requests[0].page_size <= 100)
  assert.equal(restored.state.entries.value.length, 60)
})

test('desktop author collapse survives library navigation without changing the selected author', async t => {
  const app = setupComponent('App', t)
  const library = setupComponent('Library', t, {}, app.store)
  assert.equal(app.store.libraryAuthorsCollapsed, false)
  library.state.author.value = 'Selected author'
  app.state.toggleLibraryAuthors()
  await vue.nextTick()
  assert.equal(app.store.libraryAuthorsCollapsed, true)
  assert.equal(library.state.author.value, 'Selected author')
  library.unmount()
  const returned = setupComponent('Library', t, {}, app.store)
  assert.equal(returned.store.libraryAuthorsCollapsed, true)
  assert.equal(returned.state.author.value, 'Selected author')
  app.state.toggleLibraryAuthors()
  assert.equal(app.store.libraryAuthorsCollapsed, false)
  assert.equal(returned.state.author.value, 'Selected author')
})

test('desktop author collapse does not block narrow-window author selection', async t => {
  const app = setupComponent('App', t)
  const library = setupComponent('Library', t, {}, app.store)
  const previousWidth = window.innerWidth
  t.after(() => { window.innerWidth = previousWidth })
  app.state.toggleLibraryAuthors()
  window.innerWidth = 390
  library.state.updateViewport()
  library.state.authorsOpen.value = true
  await vue.nextTick()
  assert.equal(library.state.authorsInline.value, true)
  assert.equal(library.state.authorsOpen.value, true)
  library.state.selectAuthor('Mobile author')
  assert.equal(library.state.author.value, 'Mobile author')
  assert.equal(library.state.authorsOpen.value, false)
  assert.equal(app.store.libraryAuthorsCollapsed, true)
  window.innerWidth = 1366
  library.state.updateViewport()
  assert.equal(library.state.authorsInline.value, false)
  assert.equal(app.store.libraryAuthorsCollapsed, true)
})

test('daily merge updates remove original cards but preserve explicit task lookup', async t => {
  const { state, event } = setupComponent('Tasks', t)
  const original = {id:'live-first',status:'success',metadata:{live:{merged_into:null}}}
  state.tasks.value = [original]
  const updated = {...original,metadata:{live:{merged_into:'daily-result'}}}
  event({type:'task_update',task:updated})
  assert.equal(state.tasks.value.length,0)
  assert.equal(state.changed.value,true)
  state.query.value = 'live-first'
  state.tasks.value = [original]
  event({type:'task_update',task:updated})
  assert.equal(state.tasks.value[0].metadata.live.merged_into,'daily-result')
})

test('daily merge during a pending task query cannot restore the old separate card', async t => {
  const { state, api, event } = setupComponent('Tasks', t)
  const original = {id:'live-first',status:'success',metadata:{live:{merged_into:null}}}
  const result = deferred()
  api.taskPage = () => result.promise
  const loading = state.loadPage()
  event({type:'task_update',task:{...original,metadata:{live:{merged_into:'daily-result'}}}})
  result.resolve({items:[original],next_cursor:null})
  await loading
  assert.equal(state.tasks.value.length,0)
})

test('task details survive queue updates and index completion racing an older page response', async t => {
  const { state, api, event } = setupComponent('Tasks', t)
  const original = {id:'download',status:'running',metadata:{}}
  state.tasks.value = [original]
  const result = deferred()
  api.taskPage = () => result.promise
  const loading = state.loadPage()
  const details = {author:'完整的博主名字 🐿️',author_avatar_url:'/api/subs/7/avatar',display_title:'旅行记录 ☀️',published_at:'2024-02-03T04:34:56Z'}
  event({type:'library_indexed',task_id:original.id,...details})
  event({type:'task_update',task:{...original,status:'success'}})
  result.resolve({items:[original],next_cursor:null})
  await loading
  for (const [key,value] of Object.entries(details)) assert.equal(state.tasks.value[0][key],value)
  event({type:'task_update',task:{...original,status:'success'}})
  assert.equal(taskAuthor(state.tasks.value[0]),details.author)
  assert.equal(taskTitle(state.tasks.value[0]),details.display_title)
  assert.equal(state.tasks.value[0].author_avatar_url,details.author_avatar_url)
  assert.equal(taskContentTime(state.tasks.value[0]).value,details.published_at)
  event({type:'task_update',task:{...original,status:'success',metadata:{subscription:{author:'旧昵称'}}}})
  assert.equal(taskAuthor(state.tasks.value[0]),details.author)
})

test('task content time distinguishes publication, broadcast and recording from download times', () => {
  const task={created_at:'2026-10-21T00:00:00Z',finished_at:'2026-10-21T01:00:00Z'}
  assert.deepEqual(taskContentTime(task),{label:'发布',value:null})
  assert.deepEqual(taskContentTime({...task,published_at:'2024-02-03T04:34:56Z'}),{label:'发布',value:'2024-02-03T04:34:56Z'})
  assert.equal(taskContentTime({...task,metadata:{subscription:{published_at:'2024-02-03T04:34:56Z'}}}).value,'2024-02-03T04:34:56Z')
  const live={...task,metadata:{live:{}},started_at:'2026-10-20T12:00:00Z'}
  assert.deepEqual(taskContentTime(live),{label:'录制开始',value:live.started_at})
  assert.deepEqual(taskContentTime({...live,broadcast_started_at:'2026-10-20T11:00:00Z'}),{label:'开播',value:'2026-10-20T11:00:00Z'})
})

test('a late refresh cannot put a deleted download back into the summary or preview', async t => {
  const first = deferred()
  const original = accountApi.tasks
  const saved = accountStore.tasks
  const preview = accountStore.downloadState.task
  t.after(() => {
    accountApi.tasks = original
    accountStore.tasks = saved
    accountStore.downloadState.task = preview
  })
  const task = { id: 'removed', status: 'success' }
  accountStore.tasks = [task]
  accountStore.downloadState.task = task
  accountApi.tasks = () => first.promise
  const request = refreshTasks()
  removeTaskSummary(task.id)
  first.resolve([task, { id: 'keep', status: 'success' }])
  await request
  assert.deepEqual(accountStore.tasks.map(item => item.id), ['keep'])
  assert.equal(accountStore.downloadState.task, null)
  accountApi.tasks = async () => [task]
  await refreshTasks()
  assert.equal(accountStore.tasks[0].id, task.id)
})

test('the task badge follows the full queue instead of the most recent page', t => {
  const { store, state } = setupComponent('App', t)
  store.tasks = [{ id: 'one', status: 'running' }]
  assert.equal(state.activeTasks.value, 1)
  store.activity = { running: 2, queued: 60, recording: 1, scanning: 4 }
  assert.equal(state.activeTasks.value, 63)
  store.activity.stale = true
  assert.equal(state.activeTasks.value, 0)
})

test('another tab deleting or restoring a task refreshes history and discards delayed pages', async t => {
  const { state, api, event } = setupComponent('Tasks', t)
  const item = { id: 'other-tab', status: 'success' }
  const stale = deferred()
  state.tasks.value = [item]
  api.taskPage = () => stale.promise
  const page = state.loadPage()
  api.taskPage = async () => ({ items: [], total: 0 })
  event({ type: 'task_deleted', task_id: item.id })
  stale.resolve({ items: [item], total: 1 })
  await page
  assert.deepEqual(state.tasks.value, [])
  assert.equal(state.total.value, 0)
  api.taskPage = async () => ({ items: [item], total: 1 })
  event({ type: 'task_restored', task_id: item.id })
  await vue.nextTick()
  assert.equal(state.tasks.value[0].id, item.id)
})

test('new downloads appear at the top of tasks without pulling readers away from history', async t => {
  const { state, api, event } = setupComponent('Tasks', t)
  const task = { id: 'fresh', status: 'running', progress: { author: '示例博主' } }
  let reads = 0
  api.taskPage = async () => { reads++; return { items: [task], next_cursor: null } }
  event({ type: 'task_update', task })
  await new Promise(resolve => setImmediate(resolve))
  assert.equal(state.tasks.value[0].id, 'fresh')
  state.cursor.value = 'previous-page'
  event({ type: 'task_update', task: { ...task, id: 'another' } })
  assert.equal(reads, 1)
  assert.equal(state.changed.value, true)
})

test('tasks identify pending subscriptions and recordings without guessing names from input links', t => {
  setupComponent('Tasks', t)
  const name = '很长但需要完整显示的名字'.repeat(30)
  assert.equal(taskAuthor({metadata:{subscription:{author:name}}}),name)
  assert.equal(taskAuthor({progress:{author:'从作品识别的博主'}}),'从作品识别的博主')
  assert.equal(taskTitle({metadata:{subscription:{title:'标题 🎉'}}}),'标题 🎉')
  assert.equal(taskAuthor({params:{url:'https://example.invalid/someone'}}),'')
  assert.equal(taskPlatform({script_id:'douyin_live',metadata:{live:{}}}),'douyin')
  assert.equal(taskTitle({metadata:{live:{}}}),'直播录制')
})

test('task pagination reaches fifth page, shows the end, and returns to earlier pages', async t => {
  const {state,api}=setupComponent('Tasks',t)
  api.taskPage=async ({cursor}) => {
    const start=Number(cursor || 0)
    return {items:Array.from({length:Math.min(50,234-start)},(_,i)=>({id:String(start+i),status:'success'})),
      next_cursor:start+50<234 ? String(start+50):null,total:234}
  }
  await state.loadPage()
  for(let i=0;i<4;i++) await state.nextPage()
  assert.equal(state.previous.value.length,4)
  assert.equal(state.tasks.value.length,34)
  assert.equal(state.nextCursor.value,null)
  assert.equal(state.total.value,234)
  await state.nextPage()
  assert.equal(state.previous.value.length,4)
  await state.previousPage()
  assert.equal(state.tasks.value[0].id,'150')
  assert.equal(state.previous.value.length,3)
})


test('home leaves cached status visible on failure and replaces it only after a successful retry', async t => {
  const vm = setupComponent('Home', t)
  const prior = { downloads:{running:2,queued:70,items:[]}, live:{active:0,enabled:1}, scans:{active:0}, recent:[] }
  vm.state.data.value = prior
  vm.api.home = async () => { throw new Error('offline') }
  await vm.state.refresh()
  assert.equal(vm.state.downloads.value.queued, 70)
  assert.match(vm.state.error.value, /重试/)
  vm.api.home = async () => ({...prior,downloads:{running:0,queued:1,items:[]}})
  await vm.state.refresh()
  assert.equal(vm.state.error.value, '')
  assert.equal(vm.store.homeState.data.downloads.queued, 1)
})

test('home deduplicates requests and discards a response after leaving the page', async t => {
  const vm = setupComponent('Home', t), response = deferred()
  let requests = 0, signal
  vm.api.home = async received => { requests++; signal=received; return response.promise }
  const first = vm.state.refresh()
  await vm.state.refresh()
  assert.equal(requests, 1)
  vm.unmount()
  assert.equal(signal.aborted, true)
  response.resolve({downloads:{running:9},recent:[]})
  await first
  assert.equal(vm.store.homeState.data, null)
})
