export function taskAuthor(task) {
  const values = [task.author, task.progress?.author, task.metadata?.subscription?.author,
    task.metadata?.live?.author, task.metadata?.content?.author]
  return values.find(value => typeof value === 'string' && value.trim())?.trim() || ''
}

export function taskAuthorLabel(task) {
  return taskAuthor(task) || ({ queued: '等待识别博主', running: '正在识别博主' }[task.status] || '博主待识别')
}

export function taskAuthorAvatar(task) {
  if (task.author_avatar_url || task.avatar_url) return task.author_avatar_url || task.avatar_url
  const id = task.progress?.author_id
  const platform = taskPlatform(task)
  return id && ['weibo', 'douyin'].includes(platform) ? `/api/authors/${platform}/${encodeURIComponent(id)}/avatar` : null
}

export function taskTitle(task) {
  const values = [task.display_title, task.metadata?.subscription?.title, task.params?.title]
  return values.find(value => typeof value === 'string' && value.trim())?.trim()
    || (task.metadata?.live ? '直播录制' : '内容标题待获取')
}

export function taskPlatform(task) {
  return task.metadata?.live ? 'douyin' : task.script_id
}

export function taskContentTime(task) {
  if (task.metadata?.live) {
    return task.broadcast_started_at
      ? { label: '开播', value: task.broadcast_started_at }
      : { label: '录制开始', value: task.recording_started_at || task.started_at || null }
  }
  return { label: '发布', value: task.published_at || task.metadata?.subscription?.published_at || null }
}

export function mergeTaskSummary(previous, incoming) {
  // Queue events omit catalog details. Keep them across status/progress updates.
  const result = {...incoming, author:incoming.author || previous?.author || taskAuthor(incoming) || taskAuthor(previous || {}) || null}
  if (previous?.media_recycled !== undefined && incoming.media_recycled === undefined) result.media_recycled = previous.media_recycled
  for (const key of ['author_avatar_url', 'display_title', 'published_at', 'broadcast_started_at', 'recording_started_at']) {
    result[key] = incoming[key] || previous?.[key] || null
  }
  return result
}
