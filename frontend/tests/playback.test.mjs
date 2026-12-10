import test from 'node:test'
import assert from 'node:assert/strict'
import { applyDefaultVolume, resumeGalleryIndex, trackVideoPosition } from '../src/playback.js'

test('new videos use the saved volume, including zero, without changing the preference', () => {
  for (const value of [0, 25, 50, 100]) {
    const media = { muted: false, volume: 1 }
    applyDefaultVolume({ target: media }, value)
    assert.equal(media.volume, value / 100)
    media.volume = 0.7
    const next = { muted: false, volume: 1 }
    applyDefaultVolume({ target: next }, value)
    assert.equal(next.volume, value / 100)
  }
})

test('Live previews remain muted and invalid or absent settings use a safe default', () => {
  for (const media of [{ muted: true, volume: 0 }, { defaultMuted: true, volume: 0 }]) {
    applyDefaultVolume({ target: media }, 80)
    assert.equal(media.volume, 0)
  }
  for (const preference of [undefined, null, NaN, Infinity, '90']) {
    const media = { muted: false, volume: 1 }
    applyDefaultVolume({ target: media }, preference)
    assert.equal(media.volume, 0.5)
  }
  for (const [preference, expected] of [[-1, 0], [101, 1]]) {
    const media = { volume: 0.5 }
    applyDefaultVolume({ target: media }, preference)
    assert.equal(media.volume, expected)
  }
  applyDefaultVolume(null, 50)
})

function bookmarks(t) {
  const values = new Map(), writes = []
  const original = Object.getOwnPropertyDescriptor(globalThis, 'localStorage')
  const storage = {
    getItem: key => values.get(key) ?? null,
    setItem(key, value) { values.set(key, value); writes.push(key) },
    removeItem: key => values.delete(key),
  }
  Object.defineProperty(globalThis, 'localStorage', {configurable:true, value:storage})
  t.after(() => original ? Object.defineProperty(globalThis, 'localStorage', original) : delete globalThis.localStorage)
  const parts = ['first','second'].map(id => ({id, type:'video', rel:'recording.mp4', segment:{id:'part-'+id}}))
  const entry = {id:'anchor', collection:{id:'session'}, gallery:parts}
  const video = () => Object.assign(new EventTarget(), { readyState:1, duration:180, currentTime:0,
    paused:true, ended:false, play() { this.paused = false; return Promise.resolve() } })
  return {storage, values, writes, parts, entry, video}
}

test('a collection resumes the watched asset across viewers and preserves explicit segment selection', t => {
  const {entry, parts, video} = bookmarks(t)
  const first = video(), player = trackVideoPosition(first, entry, parts[1])
  first.currentTime = 64.8
  first.dispatchEvent(new Event('seeked'))
  player.dispose()
  const reordered = {...entry, gallery:[parts[1],parts[0]], initial_gallery_index:1}
  assert.equal(resumeGalleryIndex(reordered, 'anchor'), 0)
  assert.equal(resumeGalleryIndex(reordered, 'specific-part'), 1)
  assert.equal(resumeGalleryIndex(entry, 'anchor', 'part-first'), 0)
  assert.equal(resumeGalleryIndex({...entry, gallery:[parts[0]]}, 'anchor'), 0)
  const second = video()
  second.readyState = 0
  const reopened = trackVideoPosition(second, entry, parts[1])
  assert.equal(reopened.startPosition, 64.8)
  reopened.dispose() // Closing before the media has loaded must preserve the checkpoint.
  const callback = []
  const again = trackVideoPosition(second, entry, parts[1], {onResume:value => callback.push(value)})
  second.readyState = 1
  second.dispatchEvent(new Event('loadedmetadata'))
  assert.equal(second.currentTime, 64.8)
  assert.deepEqual(callback, [64.8])
  again.restart()
  assert.equal(second.currentTime, 0)
  assert.equal(second.paused, false)
  again.dispose()
  assert.equal(trackVideoPosition(video(), entry, parts[1]).startPosition, 0)
})

test('playing updates the durable bookmark immediately, including within the same second', t => {
  const {entry, parts, values, writes, video} = bookmarks(t)
  const original = globalThis.window
  globalThis.window = new EventTarget()
  t.after(() => original === undefined ? delete globalThis.window : globalThis.window = original)
  const v = video(), binding = trackVideoPosition(v, entry, parts[0])
  const key = 'media-squirrel:playback:video:' + parts[0].id
  v.paused = false
  v.dispatchEvent(new Event('playing'))
  for (const seconds of [0.125, 0.375, 0.625, 1.125]) {
    v.currentTime = seconds
    v.dispatchEvent(new Event('timeupdate'))
    assert.equal(values.get(key), String(seconds))
  }
  const updated = writes.length
  v.dispatchEvent(new Event('timeupdate'))
  assert.equal(writes.length, updated)
  v.currentTime = 0.25
  v.dispatchEvent(new Event('seeked'))
  assert.equal(values.get(key), '0.25')
  v.currentTime = 0.3125
  globalThis.window.dispatchEvent(new Event('pagehide'))
  assert.equal(values.get(key), '0.3125')
  binding.dispose()
  v.currentTime = 99
  v.dispatchEvent(new Event('timeupdate'))
  const next = trackVideoPosition(video(), entry, parts[0])
  assert.equal(next.startPosition, 0.3125)
  next.dispose()
})

test('completed videos clear their point, auto-advance starts fresh, and Live photos never create a point', t => {
  const {entry, parts, video, values, storage} = bookmarks(t)
  const v = video()
  const first = trackVideoPosition(v, entry, parts[1])
  v.currentTime = 37
  v.dispatchEvent(new Event('seeked'))
  first.dispose()
  const next = video(), auto = trackVideoPosition(next, entry, parts[1], {fromStart:true})
  assert.equal(next.currentTime, 0)
  assert.equal(auto.startPosition, 0)
  next.dispatchEvent(new Event('playing'))
  next.currentTime = 180
  next.ended = true
  auto.dispose() // The task player advances from its own ended listener.
  assert.equal(values.size, 0)
  assert.equal(trackVideoPosition(video(), entry, {...parts[0],live:true}), null)
  storage.getItem = storage.setItem = () => { throw new Error('Storage disabled') }
  const playable = trackVideoPosition(video(), entry, parts[0])
  assert.equal(playable.startPosition, 0)
  playable.restart()
  playable.dispose()
})
