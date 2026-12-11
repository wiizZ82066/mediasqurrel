export const liveLabels = {
  disabled:'未开启录播', waiting:'开播状态待检查', offline:'未开播', capacity:'已开播 · 等待录制空位',
  error:'开播状态待确认', checking:'检查直播中', connecting:'已开播 · 正在连接', recording:'已开播 · 录制中',
  stalled:'视频暂未更新', stale:'录播状态待刷新', finalizing:'正在保存', recovering:'正在恢复录播',
  completed:'下播后结束', stopped:'已手动停止', interrupted:'录制中断',
}
export function liveState(monitor) { return monitor?.runtime_status || monitor?.status || 'disabled' }
export function laterOfflineCheck(record, monitor) {
  const last = monitor?.record
  if (monitor?.status !== 'offline' || last?.status !== 'interrupted'
      || !(Date.parse(monitor.checked_at) > Date.parse(last.finished_at))) return ''
  return (record.id === last.id || record.parts?.some(part => part.id === last.id)) ? monitor.checked_at : ''
}
export function recordingOutcome(record) {
  if (record.is_aggregate && record.status === 'completed' && record.chat_status === 'captured_with_gaps') {
    return '本场已结束 · 合集含缺口'
  }
  if (record.reason === 'next_session') return record.status === 'completed' ? '上一场直播已结束' : '本场已结束 · 视频未入库'
  if (record.status !== 'interrupted') return liveLabels[record.status] || '状态待确认'
  if (record.is_aggregate) return '合集 · 末段录制未完整结束'
  if (!record.entry_id && record.reason === 'offline') return '已下播 · 视频未入库'
  return ({
    network: '录制连接中断', disconnect: '录制连接提前结束', end_unconfirmed: '下播状态待确认', shutdown: '程序退出',
    restart: '程序退出后恢复', disk_full: '存储空间不足', worker_error: '录制异常',
  })[record.reason] || '录制中断'
}
export function liveDuration(value) {
  const n=Math.max(0,Math.floor(Number(value)||0))
  return `${Math.floor(n/3600)}:${String(Math.floor(n/60)%60).padStart(2,'0')}:${String(n%60).padStart(2,'0')}`
}
export function liveSize(value) {
  const n=Math.max(0,Number(value)||0)
  return n>=1024**3 ? `${(n/1024**3).toFixed(2)} GB` : `${(n/1024**2).toFixed(1)} MB`
}
// Interpolate across the three-second polling interval, with a fixed limit when the writer falls silent.
export function recordingSeconds(record, sampledAt, now, fallback = 0) {
  if (!record) return Math.floor(fallback || 0)
  const saved = Math.max(0, Number(record.duration_seconds) || 0)
  if (record.status !== 'recording' || !Number.isFinite(sampledAt)) return Math.floor(saved)
  const age = Math.max(0, record.progress_age || 0) + Math.max(0, now - sampledAt) / 1000
  return Math.floor(saved + Math.min(4, age))
}
export function livePresentation(monitor) {
  const state=liveState(monitor), record=monitor?.record
  const active=['recording','connecting','stalled','finalizing'].includes(state)
  const tone=['error','stalled'].includes(state)?'warning':active?'recording':'neutral'
  let detail=''
  if(active && record) detail=`${liveDuration(record.duration_seconds)} · ${liveSize(record.bytes)} · 弹幕 ${record.chat?.messages || 0} 条`
  else if(state==='error') detail=monitor.error || '请展开查看失败原因'
  else if(monitor?.enabled && monitor.next_check_at) detail=`下次检查 ${new Date(monitor.next_check_at).toLocaleString('zh-CN',{hour12:false})}`
  else if(monitor?.enabled && !monitor.next_check_at) detail='当前检查计划已结束'
  return {state,active,tone,label:liveLabels[state] || '状态待确认',detail}
}
