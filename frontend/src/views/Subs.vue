<script setup>
import { computed, nextTick, onBeforeUnmount, onMounted, reactive, ref, watch } from 'vue'
import { api } from '../api.js'
import { useRoute } from 'vue-router'
import LiveStatus from '../components/LiveStatus.vue'
import { liveState } from '../live-status.js'
const route=useRoute()
const liveMonitors=ref({}), liveError=ref(''), liveLoaded=ref(false)
let liveTimer
const liveLoading = ref(false)
const liveCounts=computed(()=>{
  const values=Object.values(liveMonitors.value)
  return {recording:values.filter(m=>['recording','connecting','stalled','finalizing'].includes(liveState(m))).length,
    enabled:values.filter(m=>m.enabled).length, errors:values.filter(m=>liveState(m)==='error').length}
})
async function refreshLive(){
  if(liveLoading.value || disposed)return
  liveLoading.value=true
  try{const data=await api.liveMonitors();if(!disposed){liveMonitors.value=Object.fromEntries(data.items.map(m=>[m.sub_id,m]));liveError.value='';liveLoaded.value=true}}
  catch(e){if(!disposed)liveError.value='录播状态暂未刷新：'+e.message}
  finally{liveLoading.value=false}
}
function refreshLiveSettings(){refresh();refreshLive()}

import { store, refreshSubs, toast } from '../store.js'
import ActivityProgress from '../components/ActivityProgress.vue'
import AppIcon from '../components/AppIcon.vue'
import PlatformLogo from '../components/PlatformLogo.vue'
import Avatar from '../components/Avatar.vue'
import SchedulePanel from '../components/SchedulePanel.vue'
import LiveRecordingPanel from '../components/LiveRecordingPanel.vue'
import IntervalPicker from '../components/IntervalPicker.vue'
const detailPanel = ref(null)
function openPanel(id, kind, toggle = true) {
  const current = detailPanel.value
  if (toggle && current?.id === id && current.kind === kind) {
    detailPanel.value = null
    return
  }
  const visited = current?.id === id ? current.visited : []
  detailPanel.value = { id, kind, visited: visited.includes(kind) ? visited : [...visited, kind] }
}
const shownPanel = (id, kind) => detailPanel.value?.id === id && detailPanel.value.kind === kind
const visitedPanel = (id, kind) => detailPanel.value?.id === id && detailPanel.value.visited.includes(kind)
import SubscriptionFilterPanel from '../components/SubscriptionFilterPanel.vue'
import { parseDownloadTags, downloadFilterLabel } from '../subscription-filter.js'
import { scanCoverageNotice, scanStatusText, scanBadge } from '../subscription-scan.js'
import { subscriptionHomepage, newerBatch } from '../subscription-homepage.js'
const batchSubmitting=ref(false)
const batchRunning=computed(()=>store.subBatch?.status==='running')
const batchProgress=computed(()=>{const b=store.subBatch;return {label:`已处理 ${b?.completed || 0} / ${b?.total || 0} 位博主`,percent:b?.total?100*b.completed/b.total:100}})
async function scanAll(){if(batchSubmitting.value || batchRunning.value)return;batchSubmitting.value=true;try{store.subBatch=newerBatch(store.subBatch,await api.refreshAllSubs());toast(store.subBatch.already_running?'全部刷新已在进行':`已安排 ${store.subBatch.total} 位博主；跳过 ${store.subBatch.paused} 位暂停订阅`,'info')}catch(e){toast(e.message,'error')}finally{batchSubmitting.value=false}}
const loading=ref(true), adding=ref(false), searching=ref(false), onlineResults=ref([]), localAuthors=ref([]), searchOpen=ref(false), searchError=ref(''), needCaptcha=ref(false), activeIndex=ref(-1), scanning=reactive({})
const form=reactive({platform:'douyin',nickname:'',blogger_id:'',homepage:'',interval_minutes:30,avatar_url:''})
const listQuery=ref(''), listPlatform=ref(''), listState=ref(''), addOpen=ref(false), filtersOpen=ref(false), newTags=ref('')
let localAuthorsLoaded=false
const platformName={douyin:'抖音',weibo:'微博'}
let debounceTimer=null, blurTimer=null, request=null, searchSequence=0, disposed=false, picking=false
const keyword=computed(()=>form.nickname.trim())
const localMatches=computed(()=>localAuthors.value.filter(item=>item.platforms?.[form.platform] && (!keyword.value || item.name.toLowerCase().includes(keyword.value.toLowerCase()))).slice(0,6))
const options=computed(()=>[...localMatches.value.map(item=>({local:true,item})),...onlineResults.value.map(item=>({local:false,item}))])
const shownSubs=computed(()=>store.subs.filter(sub=>{
  const query=listQuery.value.trim().toLowerCase()
  return (!query || [sub.nickname,sub.blogger_id,sub.homepage].some(value=>String(value || '').toLowerCase().includes(query))) && (!listPlatform.value || sub.platform===listPlatform.value) && (!listState.value || (listState.value==='enabled'?!!sub.enabled:listState.value==='paused'?!sub.enabled:['error','failed','interrupted'].includes(sub.last_status) || sub.scan?.status==='failed'))
}))
watch(() => !loading.value && shownSubs.value.find(sub => sub.id === Number(route.query.live) && sub.platform === 'douyin')?.id, async id => {
  if (!id) return
  openPanel(id, 'live', false)
  await nextTick()
  if (shownPanel(id, 'live')) document.getElementById('live-' + id)?.closest('.sub-card')?.scrollIntoView({block:'start'})
}, { immediate: true })
const filterSummary=computed(()=>[listQuery.value.trim()?'搜索：'+listQuery.value.trim():'',platformName[listPlatform.value],{enabled:'已启用',paused:'已暂停',error:'上次出错'}[listState.value]].filter(Boolean).join(' · ') || '全部订阅')
watch(addOpen,open=>{
  if(!open){stopSearch();searchOpen.value=false;clearTimeout(blurTimer);return}
  if(!localAuthorsLoaded)api.localAuthors().then(result=>{if(!disposed){localAuthors.value=result;localAuthorsLoaded=true}}).catch(()=>{})
})
function stopSearch(){clearTimeout(debounceTimer);request?.abort();searchSequence++;searching.value=false}
watch(keyword,()=>{stopSearch();onlineResults.value=[];needCaptcha.value=false;searchError.value='';activeIndex.value=-1;if(picking){picking=false;searchOpen.value=false;return}form.blogger_id='';form.avatar_url='';searchOpen.value=!!keyword.value;if(addOpen.value && keyword.value)debounceTimer=setTimeout(runSearch,400)})
watch(()=>form.platform,()=>{stopSearch();form.blogger_id='';form.avatar_url='';onlineResults.value=[];needCaptcha.value=false;if(addOpen.value && keyword.value)debounceTimer=setTimeout(runSearch,400)})
async function runSearch(){if(!addOpen.value || !keyword.value)return;request?.abort();request=new AbortController();const sequence=++searchSequence;const q=keyword.value;searching.value=true;searchError.value='';try{const result=await api.searchBlogger(form.platform,q,request.signal);if(disposed || sequence!==searchSequence)return;onlineResults.value=result.results || [];needCaptcha.value=!!result.captcha_required;searchOpen.value=true}catch(e){if(sequence===searchSequence && e.name!=='AbortError')searchError.value=e.message}finally{if(sequence===searchSequence)searching.value=false}}
function pick(option){stopSearch();const item=option.item;picking=form.nickname!==(option.local?item.name:item.nickname);form.nickname=option.local?item.name:item.nickname;form.blogger_id=option.local?item.platforms[form.platform]:item.blogger_id;form.avatar_url=option.local?'':item.avatar_source || item.avatar || '';form.homepage=item.homepage || '';searchOpen.value=false;activeIndex.value=-1}
function onSearchKey(event){if(event.key==='Escape'){searchOpen.value=false;stopSearch();return}if(!searchOpen.value || !options.value.length)return;if(['ArrowDown','ArrowUp'].includes(event.key)){event.preventDefault();activeIndex.value=(activeIndex.value+(event.key==='ArrowDown'?1:-1)+options.value.length)%options.value.length}else if(event.key==='Enter'){event.preventDefault();pick(options.value[activeIndex.value] || options.value[0])}}
function closeDropdown(){clearTimeout(blurTimer);blurTimer=setTimeout(()=>{searchOpen.value=false},150)}
function parseIdentity(value){const text=value.trim();if(!/^https?:\/\//i.test(text))return text;const url=new URL(text);if(form.platform==='weibo' && /(^|\.)weibo\.(com|cn)$/.test(url.hostname)){const match=url.pathname.match(/^\/(?:u\/)?(\d+)(?:\/|$)/);if(match){form.homepage=text;return match[1]}}if(form.platform==='douyin' && /(^|\.)douyin\.com$/.test(url.hostname)){const match=url.pathname.match(/^\/user\/([^/]+)/);if(match){form.homepage=text;return match[1]}}throw new Error('无法从此链接识别博主 ID，请使用完整博主主页或搜索结果。')}
async function refresh(){try{await refreshSubs()}catch(e){toast('订阅加载失败：'+e.message,'error')}finally{loading.value=false}}
async function add(){adding.value=true;try{const id=parseIdentity(form.blogger_id);if(!id)throw new Error('请先选择博主或填写博主 ID。');if(store.subs.some(sub=>sub.platform===form.platform && sub.blogger_id===id)){toast('该博主已经订阅，可在下方调整计划','info');return}await api.addSub({...form,blogger_id:id,download_filter:parseDownloadTags(newTags.value)});toast('订阅已添加，首次扫描只建立基线','success');picking=true;form.nickname='';form.blogger_id='';form.homepage='';form.avatar_url='';newTags.value='';searchOpen.value=false;await refresh()}catch(e){toast(e.message,'error')}finally{adding.value=false}}
async function toggle(sub){try{await api.updateSub(sub.id,{enabled:sub.enabled?0:1});await refresh()}catch(e){toast(e.message,'error')}}
async function remove(sub){if(!window.confirm(`删除订阅「${displayName(sub)}」？已下载媒体与任务记录仍会保留。`))return;try{await api.removeSub(sub.id);await refresh();toast('订阅已删除','info')}catch(e){toast(e.message,'error')}}
function displayName(sub){const nickname=String(sub.nickname || '').trim();return nickname && nickname!==String(sub.blogger_id || '').trim()?nickname:`未命名${platformName[sub.platform] || ''}博主`}
const openingProfiles = reactive(new Set())
function profileLink(sub) {
  const weibo = sub.platform === 'weibo'
  const hint = weibo ? '独立窗口，Ctrl + 点击可用当前浏览器打开' : '新标签页'
  return {
    href: subscriptionHomepage(sub), target: '_blank', rel: 'noopener noreferrer',
    title: weibo ? hint : undefined, 'aria-label': `打开 ${displayName(sub)} 的主页（${hint}）`,
    'aria-busy': openingProfiles.has(sub.id),
  }
}
async function openProfile(event, sub) {
  if (sub.platform !== 'weibo' || event.defaultPrevented || event.button !== 0 ||
      event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return
  event.preventDefault()
  if (openingProfiles.has(sub.id)) return
  openingProfiles.add(sub.id)
  try { await api.openWeiboProfile(sub.id) }
  catch (error) { toast(error.message, 'error') }
  finally { openingProfiles.delete(sub.id) }
}
function isScanning(sub){return scanning[sub.id] || sub.scan?.status==='running' || (batchRunning.value && [...(store.subBatch.queued_ids || []),...(store.subBatch.running_ids || [])].includes(sub.id))}
function statusBadge(sub){return scanBadge(sub,isScanning(sub))}
function scanState(sub){return scanning[sub.id] && sub.scan?.status!=='running'?{status:'running',progress:{label:'正在准备扫描…',percent:null}}:sub.scan}
function scanNotice(sub){return ['success','partial'].includes(sub.scan?.status)?scanCoverageNotice(sub.scan.coverage,sub.platform):''}
async function scanNow(sub) {
  if (isScanning(sub)) return
  scanning[sub.id] = true
  try {
    const result = await api.scanSub(sub.id)
    if (result.already_running) return toast('此订阅已有扫描在运行', 'info')
    if (result.error) return toast('扫描失败：' + result.error, 'error')
    const notice = scanCoverageNotice(result.coverage, sub.platform)
    const isBaseline = result.baseline != null
    let text
    if (isBaseline) {
      text = `已建立基线，共 ${result.baseline} 条内容`
    } else {
      text = result.new_items?.length ? `发现 ${result.new_items.length} 条可下载内容，入队结果可从记录查看`
        : notice ? '已检查可见作品，无法确认是否有其他更新' : '扫描完成，暂无待下载内容'
      if (result.skipped) text += `；${result.skipped} 条不符合微博下载条件`
      if (result.filtered) text += `；${result.filtered} 条未命中标签`
      if (result.pending_filter) text += `；${result.pending_filter} 条待完整正文`
    }
    toast(text + (notice ? '；' + notice : ''), isBaseline && !notice ? 'success' : 'info')
  } catch (e) {
    toast(e.message, 'error')
  } finally {
    delete scanning[sub.id]
    await refresh()
  }
}
function time(value){if(!value)return '尚未扫描';const date=new Date(value);return Number.isNaN(date.getTime())?value:new Intl.DateTimeFormat('zh-CN',{dateStyle:'short',timeStyle:'short',hour12:false}).format(date)}
function refreshVisibleLive() { if (!document.hidden) refreshLive() }
onMounted(() => {
  refreshVisibleLive()
  liveTimer = setInterval(refreshVisibleLive, 5000)
  document.addEventListener('visibilitychange', refreshVisibleLive)
  const content = document.querySelector('.content')
  if (content) content.scrollTop = 0
  refresh()
  api.subBatch().then(batch => { if (!disposed) store.subBatch = newerBatch(store.subBatch, batch) }).catch(() => {})
})
onBeforeUnmount(() => {
  disposed = true
  if (liveTimer != null) {
    clearInterval(liveTimer)
    document.removeEventListener('visibilitychange', refreshVisibleLive)
  }
  stopSearch()
  clearTimeout(blurTimer)
})
</script>
<template>
  <div class="subscriptions-view"><h1 class="page-title">博主订阅</h1>
    <div v-if="liveCounts.enabled || liveCounts.recording || liveError" class="live-overview card" role="status"><strong>直播录制</strong><span>{{liveCounts.recording}} 路录制中 · {{liveCounts.enabled}} 位已开启自动录播<span v-if="liveCounts.errors"> · {{liveCounts.errors}} 位等待重试</span></span><span v-if="liveError" class="error-text">{{liveError}}</span><button class="btn btn-ghost btn-sm" :disabled="liveLoading" @click="refreshLive">刷新状态</button></div>
    <div class="subscriptions-toolbar"><button class="btn btn-primary" :disabled="loading || batchSubmitting || batchRunning || !store.subs.some(s=>s.enabled)" title="刷新全部已启用订阅，暂停的订阅不会扫描" @click="scanAll"><AppIcon name="scan" :size="18"/>{{ batchRunning?'全部刷新中…':'全部刷新' }}</button><button class="btn btn-ghost" :aria-expanded="addOpen" aria-controls="subscription-add" @click="addOpen=!addOpen">{{ addOpen?'收起添加订阅':'添加订阅' }}</button><button class="btn btn-ghost" :aria-expanded="filtersOpen" aria-controls="subscription-filters" @click="filtersOpen=!filtersOpen">{{ filtersOpen?'收起订阅筛选':'筛选订阅' }}</button><p class="active-filter-summary" aria-live="polite">{{ filterSummary }} · {{ shownSubs.length }} 位博主</p></div>
    <div v-if="batchRunning" class="batch-summary card" role="status"><ActivityProgress status="running" :progress="batchProgress" label="全部订阅刷新进度"/><p>暂停未参与 {{ store.subBatch.paused }} 位 · 失败 {{ store.subBatch.failed }} · 跳过 {{ store.subBatch.skipped }}（已在扫描、暂停或已删除）。逐位结果可从“计划与记录”查看。</p></div>
    <section id="subscription-add" v-show="addOpen" class="card add-card"><div class="add-heading"><h2>添加订阅</h2></div>
      <form @submit.prevent="add"><div class="add-grid"><label>平台<select v-model="form.platform" class="select"><option value="douyin">抖音</option><option value="weibo">微博</option></select></label><label class="search-field">搜索平台博主<div class="search-box"><input v-model="form.nickname" class="input" placeholder="输入昵称，选中结果后添加" autocomplete="off" role="combobox" :aria-expanded="searchOpen" aria-controls="blogger-results" @focus="searchOpen=true" @blur="closeDropdown" @keydown="onSearchKey"><button v-if="searching" type="button" class="cancel-search" @click="stopSearch">取消搜索</button><div v-if="searchOpen && keyword" id="blogger-results" class="search-drop" role="listbox"><p class="drop-section">本地作者与 {{ platformName[form.platform] }} 搜索结果</p><button v-for="(option,index) in options" :key="(option.local?'local:':'online:')+(option.item.blogger_id || option.item.name)" type="button" class="drop-item" :class="{active:activeIndex===index}" role="option" :aria-selected="activeIndex===index" @mousedown.prevent="pick(option)"><Avatar :src="option.item.avatar_url || option.item.avatar" :name="option.item.nickname || option.item.name" :size="32"/><span>{{ option.item.nickname || option.item.name }}<small>{{ option.local?'本地存档':option.item.followers_text || '平台博主' }}</small></span></button><p v-if="searching" class="drop-message">正在搜索…</p><p v-else-if="searchError" class="drop-message error-text">{{ searchError }}</p><p v-else-if="!options.length && !needCaptcha" class="drop-message">没有匹配结果。也可以直接填写博主 ID 或主页。</p><p v-if="needCaptcha" class="drop-message">平台暂时无法返回搜索结果，可输入博主主页继续添加。</p></div></div></label><label>博主 ID / 完整主页<input v-model="form.blogger_id" class="input" required :placeholder="form.platform==='weibo'?'微博 UID 或主页链接':'抖音 sec_uid 或完整主页'"></label><IntervalPicker :model-value="form.interval_minutes*60" :min="300" :max="31536000" label="扫描间隔" @update:model-value="form.interval_minutes=$event/60"/></div><label class="new-download-tags">下载标签（可选）<textarea v-model="newTags" class="textarea" rows="2" maxlength="1700" placeholder="例如：旅行、美食；每行一个或用逗号分隔。留空下载全部。"></textarea></label><p class="add-hint">命中任一完整标签即可。支持 #标签、#标签# 和平台话题；最多 20 个。</p><button class="btn btn-primary" :disabled="adding">{{ adding?'添加中…':'添加订阅' }}</button><p class="add-hint">首次扫描建立基线，不自动下载全部历史内容。固定时间计划可在添加后设置。</p></form>
    </section>
    <div id="subscription-filters" v-show="filtersOpen" class="list-filters"><input v-model="listQuery" class="input" type="search" aria-label="筛选已有订阅" placeholder="筛选已有订阅：昵称、ID 或主页"><select v-model="listPlatform" class="select" aria-label="筛选订阅平台"><option value="">全部平台</option><option value="weibo">微博</option><option value="douyin">抖音</option></select><select v-model="listState" class="select" aria-label="筛选订阅状态"><option value="">全部状态</option><option value="enabled">已启用</option><option value="paused">已暂停</option><option value="error">上次出错</option></select></div>
    <div v-if="loading" class="card empty"><AppIcon name="subs" :size="60"/><p>正在读取订阅…</p></div><div v-else-if="!shownSubs.length" class="card empty"><AppIcon name="subs" :size="60"/><p>{{ store.subs.length?'没有符合筛选条件的订阅':'还没有订阅博主' }}</p></div>
    <div v-else class="sub-list"><article v-for="sub in shownSubs" :key="sub.id" class="card sub-card">
      <div class="sub-head">
        <a v-if="subscriptionHomepage(sub)" class="author-avatar" v-bind="profileLink(sub)" @click="openProfile($event, sub)">
          <Avatar :src="sub.avatar_url || sub.avatar" :name="displayName(sub)"/>
        </a>
        <Avatar v-else :src="sub.avatar_url || sub.avatar" :name="displayName(sub)"/><div class="sub-info"><h2>
          <PlatformLogo :platform="sub.platform" :size="22"/>
          <a v-if="subscriptionHomepage(sub)" class="author-name" v-bind="profileLink(sub)" @click="openProfile($event, sub)">{{ displayName(sub) }}</a>
          <span v-else>{{ displayName(sub) }}</span>
          <button v-if="statusBadge(sub)" class="scan-label" :class="statusBadge(sub).kind" :title="statusBadge(sub).title || '正在扫描此博主的更新'" :aria-expanded="shownPanel(sub.id,'schedule')" :aria-label="`${statusBadge(sub).text}，查看 ${displayName(sub)} 的扫描记录`" @click="openPanel(sub.id,'schedule')"><span aria-hidden="true" class="scan-dot"></span>{{statusBadge(sub).text}}</button><LiveStatus v-if="sub.platform==='douyin'" :monitor="liveMonitors[sub.id]" :stale="!!liveError || !liveLoaded" :expanded="shownPanel(sub.id,'live')" @open="openPanel(sub.id,'live')"/></h2></div><label class="switch"><input type="checkbox" :checked="!!sub.enabled" :aria-label="`启用 ${displayName(sub)} 的自动扫描`" @change="toggle(sub)"><span class="track"><span class="thumb"></span></span></label></div><ActivityProgress v-if="isScanning(sub) && scanState(sub)" :status="scanState(sub).status" :progress="scanState(sub).progress" :label="`${displayName(sub)} 扫描进度`"/><p v-if="shownPanel(sub.id,'schedule') && scanNotice(sub)" class="coverage-notice scan-error" role="status">{{ scanNotice(sub) }}</p><p v-if="sub.last_error" class="error-text scan-error">{{ sub.last_error }}</p><div class="sub-actions">
        <button class="btn btn-ghost btn-sm" :disabled="isScanning(sub)" @click="scanNow(sub)"><AppIcon name="scan" :size="18"/>{{ isScanning(sub)?'扫描中…':'立即扫描' }}</button>
        <button class="btn btn-ghost btn-sm" :aria-controls="'schedule-'+sub.id" :aria-expanded="shownPanel(sub.id,'schedule')" @click="openPanel(sub.id,'schedule')">计划与记录</button>
        <button class="btn btn-ghost btn-sm" :aria-controls="'tags-'+sub.id" :aria-expanded="shownPanel(sub.id,'tags')" @click="openPanel(sub.id,'tags')">下载标签</button>
        <button v-if="sub.platform==='douyin'" class="btn btn-ghost btn-sm" :aria-controls="'live-'+sub.id" :aria-expanded="shownPanel(sub.id,'live')" @click="openPanel(sub.id,'live')">直播录制</button>
        <button class="btn btn-danger-ghost btn-sm" :disabled="isScanning(sub)" @click="remove(sub)">删除订阅</button>
      </div>
      <LiveRecordingPanel v-if="visitedPanel(sub.id,'live')" v-show="shownPanel(sub.id,'live')" :id="'live-'+sub.id" :visible="shownPanel(sub.id,'live')" :sub="sub" @updated="refreshLiveSettings"/>
      <SubscriptionFilterPanel v-if="visitedPanel(sub.id,'tags')" v-show="shownPanel(sub.id,'tags')" :id="'tags-'+sub.id" :sub="sub" @updated="refresh"/>
      <section v-if="visitedPanel(sub.id,'schedule')" v-show="shownPanel(sub.id,'schedule')" :id="'schedule-'+sub.id" class="scan-details">
        <p>每 {{ sub.interval_minutes }} 分钟 · 上次 {{ time(sub.last_scan_at) }} · {{ scanStatusText(sub.last_status,sub.scan?.coverage) }}</p>
        <p>{{ downloadFilterLabel(sub.download_filter) }}</p>
        <ActivityProgress v-if="scanState(sub) && !isScanning(sub)" :status="scanState(sub).status" :progress="scanState(sub).progress" :label="displayName(sub)+' 扫描进度'"/>
        <SchedulePanel :sub="sub" @updated="refresh"/>
      </section></article></div>
  </div>
</template>
<style scoped>
.sub-head a[aria-busy="true"] { cursor: progress; opacity: .65; }
.sub-actions button[aria-expanded="true"] { background:var(--soft-blue, #edf2ff); color:var(--blue); box-shadow:inset 0 0 0 1px currentColor; }
.scan-label { display:inline-flex;align-items:center;gap:7px;padding:3px 9px;border:1px solid var(--border);border-radius:20px;font:inherit;font-size:11px;line-height:1.7;cursor:pointer;white-space:nowrap; }.scan-label.scanning { color:#31689e;background:#edf5ff; }.scan-label.new { color:#287447;background:#f1f8f4; }.scan-dot { width:7px;height:7px;border-radius:50%;background:currentColor; }.scan-label:focus-visible { outline:2px solid var(--blue);outline-offset:3px; }
.scan-details { margin-top:16px;font-size:12px;color:var(--text-2);line-height:1.8; }.sub-info h2 { flex-wrap:wrap; }
.live-overview { display:flex;align-items:center;flex-wrap:wrap;gap:10px 18px;margin-bottom:16px;padding:14px 18px;font-size:13px;line-height:1.7; }.live-overview>span { flex:1;min-width:160px; }.live-overview>button { margin-left:auto; }

.author-avatar { display:block;flex-shrink:0;border-radius:50%; }.author-name { color:inherit;text-decoration:none; }.author-name:hover { color:var(--blue);text-decoration:underline; }.author-avatar:focus-visible,.author-name:focus-visible { outline:2px solid var(--blue);outline-offset:4px; }
.batch-summary { margin-bottom:16px; padding:16px 20px; }.batch-summary p { margin-top:8px; color:var(--text-2); font-size:12px; }.sub-actions a { text-decoration:none; }
.new-download-tags { display:block; margin:12px 0; font-size:12px; color:var(--text-2); }.new-download-tags textarea { display:block; width:100%; margin-top:8px; font-size:13px; resize:vertical; }.new-download-tags + .add-hint { margin-bottom:14px; }
.add-card { position:relative; z-index:20; margin-bottom:24px; }.add-heading { display:flex; justify-content:space-between; align-items:center; gap:15px; margin-bottom:20px; }.add-heading h2 { font-size:17px; }.add-grid { display:grid; grid-template-columns:110px minmax(0,1.3fr) minmax(0,1fr) 100px; gap:14px; margin-bottom:20px; }.add-grid label { min-width:0; font-size:12px; color:var(--text-2); }.add-grid input,.add-grid select { margin-top:8px; font-size:13px; }.add-hint { color:var(--text-2); font-size:12px; line-height:1.7; margin-top:12px; }.search-field,.search-box { position:relative; }.search-drop { position:absolute; top:calc(100% + 6px); left:0; width:max(100%,300px); max-width:calc(100vw - 72px); max-height:330px; overflow:auto; background:#fbfcfd; border:1px solid var(--border); border-radius:14px; box-shadow:var(--shadow-card); padding:6px; z-index:40; }.drop-section { font-size:11px; padding:10px; }.drop-item { width:100%; display:flex; gap:10px; align-items:center; padding:10px; border:0; border-radius:10px; background:transparent; text-align:left; cursor:pointer; font-size:13px; }.drop-item.active,.drop-item:hover { background:#e7eff6; }.drop-item>span { min-width:0; flex:1; overflow-wrap:anywhere; }.drop-item small { display:block; color:var(--text-2); font-size:10px; margin-top:4px; }.drop-message { font-size:12px; padding:10px; line-height:1.7; }.cancel-search { position:absolute; bottom:-20px; right:0; border:0; background:transparent; font-size:10px; color:var(--blue); cursor:pointer; }.list-filters { display:flex; gap:12px; margin-bottom:20px; }.list-filters .input { flex:1; min-width:0; }.list-filters .select { width:140px; }.sub-list { display:flex; flex-direction:column; gap:15px; }.sub-card { padding:22px; }.sub-head { display:flex; align-items:center; gap:13px; }.sub-info { min-width:0; flex:1; }.sub-info h2 { display:flex; align-items:center; gap:8px; font-size:15px; overflow-wrap:anywhere; }.sub-info p { color:var(--text-2); font-size:11.5px; line-height:1.7; margin-top:3px; overflow-wrap:anywhere; }.sub-actions { display:flex; flex-wrap:wrap; gap:9px; margin-top:16px; }.error-text { color:#b13c30; font-size:12px; line-height:1.7; }.scan-error { margin-top:8px; }.coverage-notice { color:#9b572e; font-size:12px; line-height:1.7; }.empty p { margin-top:16px; }
.subscriptions-toolbar { display:flex; align-items:center; flex-wrap:wrap; gap:10px; margin-bottom:20px; }.subscriptions-toolbar .btn { white-space:normal; }.add-heading .add-hint { margin-top:0; }.active-filter-summary { flex:1; min-width:160px; color:var(--text-2); font-size:12px; line-height:1.6; overflow-wrap:anywhere; }.list-filters .input { width:auto; }
@media(max-width:1150px){.add-grid { grid-template-columns:1fr 1fr; }}
@media(max-width:650px){.add-heading { align-items:flex-start; flex-direction:column; }.add-grid { grid-template-columns:1fr; }.list-filters { flex-wrap:wrap; }.list-filters .input { flex-basis:100%; }.list-filters .select { flex:1; width:auto; }.sub-card { padding:18px; }.search-drop { width:100%; min-width:0; }.sub-head { gap:9px; }.sub-info h2 { font-size:14px; } }
</style>
