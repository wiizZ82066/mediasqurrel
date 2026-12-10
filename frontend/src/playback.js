// Apply the saved starting volume once metadata is ready; never persist a
// player's temporary volume adjustment over the user's default preference.
export function applyDefaultVolume(event, preference) {
  const media = event?.target
  if (!media || media.muted || media.defaultMuted) return
  const volume = typeof preference === 'number' && Number.isFinite(preference)
    ? Math.min(100, Math.max(0, preference)) : 50
  media.volume = volume / 100
}

const bookmarkPrefix = 'media-squirrel:playback:'

function selectionKey(entry) {
  if (!entry.collection && !(entry.gallery?.length > 1)) return null
  return bookmarkPrefix + 'entry:' + (entry.collection?.id || entry.id)
}

function read(key) {
  try { return globalThis.localStorage.getItem(key) } catch { return null }
}

function write(key, value) {
  try {
    if (value === null) globalThis.localStorage.removeItem(key)
    else globalThis.localStorage.setItem(key, value)
  } catch { /* Playback still works when browser storage is full or disabled. */ }
}

export function resumeGalleryIndex(entry, requestedId, segmentId) {
  const initial = entry.initial_gallery_index ?? 0
  if (segmentId) {
    const index = entry.gallery?.findIndex(item => item.segment?.id === segmentId) ?? -1
    return index >= 0 ? index : initial
  }
  const key = selectionKey(entry)
  if (!key || requestedId !== entry.id) return initial
  const last = read(key)
  const index = last ? entry.gallery.findIndex(item => item.id === last && item.type === 'video' && !item.live) : -1
  return index >= 0 ? index : initial
}

export function trackVideoPosition(video, entry, item, { fromStart = false, onResume } = {}) {
  if (!video || !entry?.id || !item?.id || item.type !== 'video' || item.live) return null
  const key = bookmarkPrefix + 'video:' + item.id
  const selection = selectionKey(entry)
  const saved = Number(read(key))
  let last = Number.isFinite(saved) && saved > 0 ? saved : 0
  const startPosition = fromStart ? 0 : last
  const events = new AbortController()
  const options = { signal: events.signal }
  let ready = false, engaged = false, lastWrite = 0

  function restore() {
    if (ready || video.readyState < 1 || !Number.isFinite(video.duration) || video.duration <= 0) return
    if (startPosition > 0 && startPosition < video.duration) {
      try { video.currentTime = startPosition } catch { return }
      onResume?.(startPosition)
    } else if (startPosition >= video.duration) {
      last = 0
      write(key, null)
    }
    ready = true
  }
  function select() {
    engaged = true
    if (selection && read(selection) !== item.id) write(selection, item.id)
  }
  function save() {
    if (!ready || !engaged || !video.readyState || video.error || video.ended || !Number.isFinite(video.currentTime)) return
    const seconds = Math.max(0, Math.floor(video.currentTime))
    if (last === seconds) return
    last = seconds
    lastWrite = performance.now()
    write(key, seconds > 0 ? String(seconds) : null)
  }
  function ended() {
    engaged = false
    last = 0
    write(key, null)
    if (selection && read(selection) === item.id) write(selection, null)
    onResume?.(0)
  }
  video.addEventListener('loadedmetadata', restore, options)
  video.addEventListener('durationchange', restore, options)
  video.addEventListener('playing', select, options)
  video.addEventListener('seeked', () => { select(); save() }, options)
  video.addEventListener('timeupdate', () => {
    if (!video.paused && performance.now() - lastWrite >= 15000) save()
  }, options)
  video.addEventListener('pause', save, options)
  video.addEventListener('ended', ended, options)
  globalThis.window?.addEventListener('pagehide', save, options)
  globalThis.document?.addEventListener('visibilitychange', () => {
    if (document.hidden) save()
  }, options)
  restore()
  return {
    startPosition,
    restart() {
      video.currentTime = 0
      select()
      save()
      onResume?.(0)
      video.play().catch(() => {})
    },
    dispose() {
      // A collection may replace its player from an earlier ended listener.
      if (video.ended) ended()
      else save()
      events.abort()
    },
  }
}
