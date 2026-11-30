import assert from 'node:assert/strict'
import { readFile } from 'node:fs/promises'
import test from 'node:test'
import * as Vue from 'vue'
import { renderToString } from '@vue/server-renderer'
import { compileScript, compileStyle, parse } from '@vue/compiler-sfc'
import postcss from 'postcss'

const source = await readFile(new URL('../src/components/ActivityProgress.vue', import.meta.url), 'utf8')
const { descriptor } = parse(source)
const script = compileScript(descriptor, { id: 'progress-test', inlineTemplate: true, genDefaultAs: 'ActivityProgress' })
const code = script.content.replace(/import\s*\{([^}]+)\}\s*from\s*['"]vue['"];?/g,
  (_match, imports) => `const {${imports.replace(/\s+as\s+/g, ':')}} = Vue;`)
const ActivityProgress = new Function('Vue', `${code}\nreturn ActivityProgress`)(Vue)
const render = (props) => renderToString(Vue.createSSRApp({ render: () => Vue.h(ActivityProgress, props) }))

test('unknown totals do not claim a percentage or reuse the measured fill', async () => {
  for (const percent of [null, undefined, NaN, Infinity, '50']) {
    const html = await render({ status: 'running', progress: { percent, completed: 2, total: 4 } })
    assert.match(html, /class="progress-indeterminate"/)
    assert.doesNotMatch(html, /class="progress-fill"|aria-valuenow=/)
    assert.match(html, /总量未知/)
    assert.match(html, /已完成 2 \/ 4/)
    assert.match(html, /aria-busy="true"/)
  }
})

test('zero and measured percentages stay grounded in the supplied value', async () => {
  for (const [input, width, caption] of [[0, 0, 0], [42.5, 42.5, 42], [100, 99, 99], [-1, 0, 0]]) {
    const html = await render({ status: 'running', progress: { percent: input } })
    assert.match(html, new RegExp(`style="width:${width}%;"`))
    assert.match(html, new RegExp(`aria-valuenow="${caption}"`))
    assert.doesNotMatch(html, /class="progress-indeterminate"/)
  }
})

test('only success fills completely; failed or cancelled work keeps its actual progress', async () => {
  const success = await render({ status: 'success', progress: { percent: null } })
  assert.match(success, /class="progress-fill" style="width:100%;"/)
  assert.match(success, /aria-valuenow="100"/)
  assert.match(success, /aria-busy="false"/)
  for (const status of ['failed', 'cancelled', 'interrupted', 'queued']) {
    const unknown = await render({ status, progress: { percent: null } })
    assert.match(unknown, /style="width:0%;"/)
    assert.doesNotMatch(unknown, /progress-indeterminate|aria-valuenow=/)
    const partial = await render({ status, progress: { percent: 37 } })
    assert.match(partial, /style="width:37%;"/)
    assert.match(partial, /aria-valuenow="37"/)
  }
})

test('indeterminate travel spans left to right, including the explicit progress-only motion exception', () => {
  const compiled = compileStyle({ source: descriptor.styles[0].content, id: 'data-v-progress-test', scoped: true })
  assert.deepEqual(compiled.errors, [])
  const css = postcss.parse(compiled.code)
  const moves = []
  const keyframes = new Map()
  css.walkDecls((declaration) => {
    const rule = declaration.parent
    if (declaration.prop === 'animation') {
      assert.equal(rule.parent.type, 'root')
      assert.equal(declaration.important, true) // beat the global reduced-motion reset
      moves.push(declaration.value)
    }
    if (declaration.prop === 'transform') {
      assert.equal(rule.parent.name, 'keyframes')
      keyframes.set(rule.selector, declaration.value)
    }

  })
  assert.equal(moves.length, 1)
  assert.match(moves[0], /linear infinite/)
  assert.equal(keyframes.get('from'), 'translateX(-100%)')
  assert.ok(parseFloat(keyframes.get('to').match(/[\d.]+/)[0]) >= 100 / .3)
})

test('a running download loops with measured media counts and bytes', async () => {
  const progress = { label: '正在下载第 2 张图片', percent: 42, completed: 1, total: 4,
    media: { photo: { completed: 1, total: 3 }, live: { completed: 0, total: 1 } },
    bytes_done: 1024, bytes_total: 4096 }
  const html = await render({ download: true, status: 'running', progress })
  assert.match(html, /progress-indeterminate/)
  assert.match(html, /图片 1\/3 · Live 图 0\/1/)
  assert.match(html, /当前文件 1.0 KB \/ 4.0 KB/)
  assert.match(html, /aria-valuenow="1"/)
  assert.match(html, /aria-valuemax="4"/)
  assert.doesNotMatch(html, /42%|progress-fill/)
  const parsing = await render({ download: true, status: 'running', progress: { label: '正在解析链接' } })
  assert.match(parsing, /progress-indeterminate/)
  assert.doesNotMatch(parsing, /aria-valuenow=|0%|总量未知/)
})

test('download results retain true counts and never animate a terminal or queued task', async () => {
  for (const status of ['success', 'failed', 'interrupted', 'cancelled', 'skipped', 'queued']) {
    const html = await render({ download: true, status, progress: { percent: 100, completed: 2, total: 3 } })
    assert.match(html, /文件 2\/3/)
    assert.doesNotMatch(html, /100%|role="progressbar"|progress-indeterminate/)
  }
  const cached = await render({ download: true, status: 'success', progress: { reused: true, percent: 100 } })
  assert.match(cached, /本地存档已核验/)
  assert.doesNotMatch(cached, /100%|文件 0/)
})
