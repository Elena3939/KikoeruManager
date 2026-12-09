const BONUS_KIND = 'circle_completion_bonus_probe'
const REFRESH_KIND = 'circle_completion_refresh_selected'

export function isCircleResultTask(item) {
  return item?.kind === BONUS_KIND || item?.kind === REFRESH_KIND
}

export function getCircleTaskResult(item) {
  const metadata = item?.details?.metadata || {}
  const metrics = new Map((item?.metrics || []).map(({ label, value }) => [label, value]))
  const read = (label, ...values) => {
    const value = values.find(value => value != null && value !== '') ?? metrics.get(label)
    if (value == null || value === '' || !Number.isFinite(Number(value))) return null
    return Number(value)
  }
  if (item.kind === BONUS_KIND) {
    const live = metadata.bonus_probe_meta || {}
    const result = metadata.bonus_probe_summary || {}
    const incomplete = read('未完成', result.incomplete_count)
    const hitCount = read('命中', result.hit_count, live.hit_count)
    const savedHits = Array.isArray(metadata.bonus_probe_hits) ? metadata.bonus_probe_hits : null
    const resultHits = (metadata.bonus_probe_result?.dates || []).flatMap(day =>
      (day.hit_rjcodes || []).map(rjcode => ({
        rjcode: String(rjcode || '').trim().toUpperCase(),
        probe_date: day.release_date || '',
      })),
    )
    const hits = savedHits ?? resultHits
    return {
      cards: [
        ['发售日', read('发售日', result.date_count, live.date_count)],
        ['实际探测', read('实际探测', result.checked_probe_count, result.probe_count, live.checked_probe_count)],
        ['命中特典', hitCount],
        ['新增写入', read('写入', result.inserted_count, live.inserted_count)],
      ],
      facts: [
        ['候选 RJ', read('候选筛选', result.candidate_count, live.candidate_count)],
        ['缓存跳过', read('缓存跳过', result.cached_candidate_count, live.cached_candidate_count)],
        ['缓存命中', read('缓存命中', metadata.bonus_probe_result?.cached_hit_count)],
        ['请求次数', read('请求', result.request_count, live.request_count)],
      ],
      context: live.release_date ? `发售日 ${live.release_date}` : '',
      notice: incomplete > 0 ? `${incomplete} 个发售日未查完，不能判定为无特典。` : '',
      hits,
      hitCount: hitCount ?? 0,
    }
  }

  const live = metadata.refresh_meta || {}
  const result = metadata.refresh_result || {}
  const processed = read('已处理', result.refreshed_count, metadata.refreshed_count, live.processed_count)
  const changed = read('变化', result.changed_count, metadata.changed_count, live.changed_count)
  return {
    cards: [
      ['选中作品', read('选中', result.selected_count, metadata.selected_count, live.total_count)],
      ['已刷新', processed],
      ['状态有变化', changed],
      ['状态无变化', processed != null && changed != null && changed <= processed ? processed - changed : null],
    ],
    facts: [],
    context: live.current_rjcode || '',
    mode: metadata.owned_only ? '本地收录状态' : '',
  }
}
