<script setup>
import { computed } from 'vue'

const props = defineProps({
  progress: { type: Object, default: null },
  status: { type: String, default: 'running' },
  label: { type: String, default: '进度' },
  download: Boolean,
})

const active = computed(() => props.status === 'running')
const percent = computed(() => {
  if (props.status === 'success') return 100
  const value = props.progress?.percent
  return typeof value === 'number' && Number.isFinite(value)
    ? Math.min(99, Math.max(0, value)) : null
})
const indeterminate = computed(() => active.value && (props.download || percent.value == null))
const message = computed(() => (props.download && props.status === 'success' && props.progress?.reused
  ? '本地存档已核验' : props.progress?.label) || {
  queued: '等待开始', running: '正在处理…', success: '已完成',
  skipped: '已跳过', failed: '处理失败', cancelled: '已取消', interrupted: '运行已中断',
}[props.status] || '等待开始')
const mediaNames = { photo: '图片', live: 'Live 图', video: '视频', cover: '封面' }
const valueText = computed(() => {
  if (props.download) {
    const progress = props.progress || {}
    if (progress.reused) return ''
    const counts = []
    for (const [kind, name] of Object.entries(mediaNames)) {
      const item = progress.media?.[kind]
      if (item?.total > 0) counts.push(`${name} ${item.completed}/${item.total}`)
    }
    if (counts.length) return counts.join(' · ')
    if (progress.total > 0 && progress.completed != null) return `文件 ${progress.completed}/${progress.total}`
    return active.value && percent.value != null ? `${Math.floor(percent.value)}%` : ''
  }
  if (percent.value != null) return `${Math.floor(percent.value)}%`
  return active.value ? '总量未知' : { skipped: '已跳过', failed: '失败', cancelled: '已取消', interrupted: '已中断' }[props.status] || '等待中'
})
const fileRange = computed(() => props.download && props.progress?.total > 0 && props.progress?.completed != null)

function formatBytes(value) {
  if (value < 1024) return `${value} B`
  if (value < 1024 ** 2) return `${(value / 1024).toFixed(1)} KB`
  if (value < 1024 ** 3) return `${(value / 1024 ** 2).toFixed(1)} MB`
  return `${(value / 1024 ** 3).toFixed(1)} GB`
}

const detail = computed(() => {
  const progress = props.progress || {}
  const parts = []
  if (!props.download && progress.total > 0 && progress.completed != null) {
    parts.push(`已完成 ${progress.completed} / ${progress.total} ${progress.unit || ''}`)
  }
  if (active.value && (progress.bytes_done > 0 || (props.download && progress.bytes_total > 0))) {
    parts.push(`当前文件 ${formatBytes(progress.bytes_done || 0)}${progress.bytes_total > 0 ? ` / ${formatBytes(progress.bytes_total)}` : ''}`)
  }
  return parts.join(' · ')
})
</script>

<template>
  <div class="activity-progress" :class="['is-' + status, { 'is-download': download }]">
    <div class="progress-caption">
      <span class="progress-message">{{ message }}<slot name="message-suffix" /></span>
      <span v-if="valueText" class="progress-value">{{ valueText }}</span>
    </div>
    <div
      v-if="!download || active"
      class="progress-track"
      role="progressbar"
      :aria-label="label"
      aria-valuemin="0"
      :aria-valuemax="fileRange ? progress.total : 100"
      :aria-valuenow="fileRange ? progress.completed : percent == null ? undefined : Math.floor(percent)"
      :aria-valuetext="[message, valueText, detail].filter(Boolean).join('，')"
      :aria-busy="active"
    >
      <span v-if="indeterminate" class="progress-indeterminate" aria-hidden="true"></span>
      <span v-else class="progress-fill" :style="{ width: `${percent ?? 0}%` }" aria-hidden="true"></span>
    </div>
    <div v-if="detail" class="progress-detail">{{ detail }}</div>
  </div>
</template>

<style scoped>
.activity-progress { margin-top: 14px; }
.progress-caption { display: flex; align-items: baseline; gap: 12px; margin-bottom: 7px; font-size: 12px; color: var(--text-2); }
.progress-message { flex: 1; min-width: 0; overflow-wrap: anywhere; }
.progress-value { flex-shrink: 0; font-variant-numeric: tabular-nums; }
.is-download { --progress-cycle: 5s; }
.is-download .progress-caption { flex-wrap: wrap; column-gap: 12px; row-gap: 3px; }
.is-download .progress-message { flex: 1 1 auto; }
.is-download .progress-value { max-width: 100%; color: var(--text); overflow-wrap: anywhere; }
.is-download:not(.is-running) .progress-caption { margin-bottom: 0; }
.progress-track { position: relative; height: 6px; overflow: hidden; border-radius: 999px; background: rgba(0, 113, 227, .09); }
.progress-fill { display: block; height: 100%; border-radius: inherit; background: var(--blue); transition: width 250ms var(--ease), background 250ms var(--ease) !important; }
/* Explicit user preference: progress alone animates independently of OS motion settings. */
.progress-indeterminate { position: absolute; inset: 0; }
.progress-indeterminate::before { content: ''; display: block; width: 30%; height: 100%; border-radius: 999px; background: var(--blue); animation: progress-slide var(--progress-cycle, 2.8s) linear infinite !important; }
.progress-detail { margin-top: 6px; font-size: 11.5px; line-height: 1.5; color: var(--text-2); font-variant-numeric: tabular-nums; }
.is-success .progress-fill { background: var(--green); }
.is-failed .progress-fill { background: var(--red); }
.is-failed .progress-track { background: rgba(255, 59, 48, .1); }
.is-failed .progress-message { color: #c52a20; }
.is-cancelled .progress-fill, .is-queued .progress-fill, .is-interrupted .progress-fill { background: #a1a1a6; }
@keyframes progress-slide { from { transform: translateX(-100%); } to { transform: translateX(333.334%); } }
</style>
