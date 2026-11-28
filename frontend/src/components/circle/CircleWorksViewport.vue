<script setup>
import { computed, nextTick, onBeforeUnmount, onMounted, ref, shallowRef, watch } from 'vue'
import { useVirtualizer } from '@tanstack/vue-virtual'
import { Calendar, Gift, Layers2, PackageCheck } from 'lucide-vue-next'
import WorkCard from './WorkCard.vue'
import WorkListRow from './WorkListRow.vue'
import { sortBonusVariants } from './bonusVariantPriority'

const props = defineProps({
  items: { type: Array, default: () => [] },
  mode: { type: String, default: 'card', validator: value => ['card', 'list'].includes(value) },
  currentPage: { type: Number, default: 1 },
  pageSize: { type: Number, default: 10 },
  pageSizes: { type: Array, default: () => [10, 20, 50, 100] },
  totalItems: { type: Number, default: null },
  serverPaging: { type: Boolean, default: false },
  selectedCodes: { type: Object, default: () => new Set() },
  flashedCodes: { type: Object, default: () => new Set() },
  locatedCodes: { type: Object, default: () => new Set() },
  coverOverrides: { type: Object, default: () => ({}) },
  coverFetchingCodes: { type: Object, default: () => new Set() },
  imageField: { type: String, default: 'image_url' },
  cornerLabel: { type: String, default: '' },
  pagerLabel: { type: String, default: '作品' },
  emptyText: { type: String, default: '没有找到符合条件的作品' },
})

const emit = defineEmits([
  'update:currentPage',
  'update:pageSize',
  'select',
  'preview',
  'reimport',
  'contextmenu',
  'ensure-cover',
  'cover-failed',
  'external-search',
])

const scrollRef = ref(null)
const viewportRef = ref(null)
const viewportWidth = ref(0)
const motionActive = ref(false)
const viewportScrolling = ref(false)
const activeImageKeys = shallowRef(new Set())
// 队列属于调度内部状态，不参与 Vue 深响应式追踪。
const loadingImageKeys = new Set()
const settledImages = new Map()
const activeImageSignatures = new Map()
let imagePumpFrame = null
const activeBonusDetail = ref(null)
const frontBonusKeys = ref(new Map())
const failedBonusImageKeys = ref(new Set())
const failedBonusCoverCodes = ref(new Set())

let resizeObserver = null
let plainImageObserver = null
const plainVisibleKeys = shallowRef(new Set())
const plainCells = new Map()
let motionTimer = null
let scrollIdleTimer = null
let mutedHoverCard = null
const imageLoadTimers = new Map()
const MAX_ACTIVE_IMAGES = 8

const safeItems = computed(() => Array.isArray(props.items) ? props.items : [])
const totalItems = computed(() => {
  const value = Number(props.totalItems)
  return props.serverPaging && Number.isFinite(value) && value >= 0 ? value : displayGroups.value.length
})
const normalizedPageSize = computed(() => {
  const size = Number(props.pageSize || 10)
  return Number.isFinite(size) && size > 0 ? size : 10
})
const pageCount = computed(() => Math.max(1, Math.ceil(totalItems.value / normalizedPageSize.value)))
const normalizedPage = computed(() => {
  const page = Number(props.currentPage || 1)
  if (!Number.isFinite(page)) return 1
  return Math.min(Math.max(1, page), pageCount.value)
})
function isStrictTrue(value) {
  if (value === true || value === 1 || value === '1') return true
  if (typeof value === 'string') return value.trim().toLowerCase() === 'true'
  return false
}

function normalizeRjcode(value) {
  const text = String(value || '').trim().toUpperCase()
  const match = text.match(/[RVB]J(\d{6}|\d{8})(?!\d)/i)
  return match ? match[0] : text
}

function itemCodes(item) {
  return [
    item?.canonical_rjcode,
    item?.display_rjcode,
    item?.rjcode,
    item?.download_plan?.rjcode,
    item?.asmr_available_rjcode,
    item?.source_compare?.work_rjcode,
    ...(Array.isArray(item?.linked_rjcodes) ? item.linked_rjcodes : []),
  ].map(normalizeRjcode).filter(Boolean)
}

function ownBonusCodes(item) {
  return [
    item?.display_rjcode,
    item?.rjcode,
    item?.download_plan?.rjcode,
    item?.asmr_available_rjcode,
    item?.source_compare?.work_rjcode,
  ].map(normalizeRjcode).filter(Boolean)
}

function bonusParentCode(item, availableCodes = new Set()) {
  if (!isStrictTrue(item?.is_bonus_work)) return ''
  const selfCodes = new Set(ownBonusCodes(item))
  const explicitParent = normalizeRjcode(item?.bonus_parent_rjcode)
  if (explicitParent && !selfCodes.has(explicitParent) && availableCodes.has(explicitParent)) return explicitParent
  const canonical = normalizeRjcode(item?.canonical_rjcode)
  if (canonical && !selfCodes.has(canonical) && availableCodes.has(canonical)) return canonical

  const linked = Array.isArray(item?.linked_rjcodes) ? item.linked_rjcodes : []
  for (const code of linked) {
    const normalized = normalizeRjcode(code)
    if (normalized && !selfCodes.has(normalized) && availableCodes.has(normalized)) return normalized
  }
  return ''
}

function canDownloadBonus(bonus) {
  const members = bonusMembers(bonus)
  if (members.length > 1) return members.some(canDownloadBonus)
  return isStrictTrue(bonus?.has_downloadable_source ?? bonus?.has_asmr_one) || Boolean(bonus?.download_plan?.rjcode || bonus?.asmr_available_rjcode)
}

const activeBonusDetailCover = computed(() => activeBonusDetail.value ? bonusMainCoverUrl(activeBonusDetail.value) : '')

function isActiveBonus(bonus) {
  const active = activeBonusDetail.value
  if (!active || !bonus) return false
  if (active === bonus) return true
  const activeCodes = new Set(bonusCodeList(active))
  return bonusCodeList(bonus).some(code => activeCodes.has(code))
}

function hasActiveBonus(bonuses = []) {
  return Array.isArray(bonuses) && bonuses.some(isActiveBonus)
}

function isCompletionOwned(item) {
  const members = bonusMembers(item)
  if (members.length > 1) return members.some(isCompletionOwned)
  return isStrictTrue(item?.server_owned) || isStrictTrue(item?.owned) || isStrictTrue(item?.completion_owned) || isStrictTrue(item?.local_owned)
}

function bonusOwnedLabel(bonus) {
  return bonus?.bonus_owned_label || (isCompletionOwned(bonus) ? '已收录' : '未收录')
}

function bonusOwnedTagClass(bonus) {
  return bonusOwnedLabel(bonus) === '已收录' ? 'is-primary' : 'is-danger'
}

function bonusDownloadLabel(bonus) {
  return bonus?.bonus_download_label || (hasLocalDownloadReadyBonus(bonus) || canDownloadBonus(bonus) ? '可下载' : '无源')
}

function bonusDownloadTagClass(bonus) {
  return bonusDownloadLabel(bonus) === '可下载' ? 'is-success' : 'is-disabled'
}

function bonusCvLabel(bonus) {
  const target = bonusActionItem(bonus)
  const cvs = Array.isArray(target?.cvs) ? target.cvs.map(value => String(value || '').trim()).filter(Boolean) : []
  if (cvs.length) return cvs.join(' / ')
  const makerName = String(target?.maker_name || '').trim()
  if (!makerName) return ''
  return makerName.split('/').map(value => value.trim()).filter(Boolean).pop() || ''
}

function isItemSelected(item) {
  return matchesWorkCodeSet(item, props.selectedCodes)
}

function hasRenderedBonuses(bonuses) {
  return Array.isArray(bonuses) && bonuses.length > 0
}

function groupHasOwnedWork(item, bonuses) {
  return isCompletionOwned(item) || (Array.isArray(bonuses) && bonuses.some(isCompletionOwned))
}

function shouldDimWorkCard(viewModel) {
  return Boolean(viewModel?.completionDimmed)
}

function shouldDimBonusCard(bonusViewModel) {
  return Boolean(bonusViewModel?.dimmed)
}

function openBonusDetail(bonus, event = null) {
  activeBonusDetail.value = preferredBonusCollection(bonus)
  const target = bonusActionItem(bonus, 'select')
  emit('select', target, event)
}

function closeBonusDetail() {
  activeBonusDetail.value = null
}

function handleBonusAction(bonus) {
  emit('reimport', bonusActionItem(bonus, 'import'))
}

function previewBonus(bonus) {
  emit('preview', bonus)
}

function forwardRowSelect(item, event) {
  emit('select', bonusActionItem(item, 'select'), event)
}

function forwardRowContextMenu(item, event) {
  emit('contextmenu', bonusActionItem(item, 'select'), event)
}

function forwardRowPreview(payload, fallbackItem = null) {
  if (payload && typeof payload === 'object') {
    previewBonus(payload)
    return
  }
  if (fallbackItem?._bonus_members?.length) {
    previewBonus(fallbackItem)
    return
  }
  emit('preview', payload)
}

function forwardRowReimport(item) {
  emit('reimport', bonusActionItem(item, 'import'))
}

function forwardRowExternalSearch(payload) {
  emit('external-search', payload)
}

function bonusDisplayTitle(item) {
  return String(item?._bonus_display_title || item?.title || '未命名特典').trim()
}

function bonusMembers(item) {
  return Array.isArray(item?._bonus_members) && item._bonus_members.length ? item._bonus_members : [item].filter(Boolean)
}

function bonusHasCover(item) {
  // 后端明确判定无封面的特典直接排除；网络暂时失败但有合法封面来源的保留。
  return item?.cover_available !== false
}

function shouldDisplayBonus(item) {
  if (!isStrictTrue(item?.is_bonus_work)) return false
  if (item.bonus_kind === 'dmm') return true
  if (item?.dlsite_cover_available === false) return false
  if (item?.cover_confirmed_missing === true) return false
  return true
}

function bonusCodeList(item) {
  return bonusMembers(item)
    .map(member => bonusCode(member))
    .filter(Boolean)
    .filter((code, index, array) => array.indexOf(code) === index)
}

function workStateCodeList(item) {
  return bonusMembers(item)
    .flatMap(member => {
      const codes = [
        member?.canonical_rjcode,
        member?.display_rjcode,
        member?.rjcode,
        member?.source_compare?.work_rjcode,
      ]
      for (const url of [member?.remote_image_url, member?.image_url, member?.thumb_image_url]) {
        const matches = String(url || '').match(/[RVB]J\d{6,8}/gi)
        if (matches?.length) codes.push(matches[matches.length - 1])
      }
      return codes
    })
    .map(value => String(value || '').trim())
    .filter(Boolean)
    .filter((code, index, array) => array.indexOf(code) === index)
}

function matchesWorkCodeSet(item, codeSet) {
  if (!codeSet?.size) return false
  return workStateCodeList(item).some(code => codeSet?.has?.(code))
}

const hasCoverOverrides = computed(() => Object.keys(props.coverOverrides || {}).length > 0)
function coverOverrideFor(item) {
  if (!hasCoverOverrides.value) return ''
  for (const code of workStateCodeList(item)) {
    const override = String(props.coverOverrides?.[code] || '').trim()
    if (override) return override
  }
  return ''
}

function isCoverFetching(item) {
  return workStateCodeList(item).some(code => props.coverFetchingCodes?.has?.(code))
}

function hasLocalDownloadReadyBonus(item) {
  return bonusMembers(item).some(member => Boolean(member?.local_download_ready))
}

function bonusActionItem(item, action = '') {
  const members = bonusMembers(item)
  if (action === 'import') return members.find(member => member?.local_download_ready) || members[0] || item
  if (action === 'preview') return members[0] || item
  if (action === 'select') return members.find(member => !isItemSelected(member)) || members[0] || item
  if (action === 'deselect') return members.find(isItemSelected) || members[0] || item
  return members[0] || item
}

function bonusCollectionViewModels(viewModel) {
  const bonuses = Array.isArray(viewModel?.bonuses) ? viewModel.bonuses : []
  return (bonusCollections.value.get(viewModel.item)?.value || []).map(collection => {
    const members = collection._bonus_members
    const owned = members.some(isCompletionOwned)
    return {
      item: collection,
      key: bonusCollectionKey(viewModel, collection),
      code: bonusCode(members[0]),
      owned,
      dimmed: groupHasOwnedWork(viewModel.item, bonuses) && !owned,
      selected: members.some(member => isItemSelected(member)),
      flashed: members.some(member => matchesWorkCodeSet(member, props.flashedCodes)),
      located: members.some(member => matchesWorkCodeSet(member, props.locatedCodes)),
    }
  })
}

function bonusKindLabel(item, paired = false) {
  return item?.bonus_kind === 'dmm' ? 'DMM 特典' : paired ? '早期特典' : '特典'
}

function frontBonus(model, bonuses) {
  return bonuses?.find(bonus => bonus.key === frontBonusKeys.value.get(model.key))
    || bonuses?.find(bonus => bonus.located)
    || bonuses?.[0]
}

watch(() => props.locatedCodes, codes => {
  if (codes?.size) frontBonusKeys.value.clear()
})

function isRearBonus(model, bonus) {
  return frontBonus(model, bonusViewModels.value.get(model.key))?.key !== bonus.key
}

function activateBonus(model, bonus, event) {
  if (!isRearBonus(model, bonus)) {
    openBonusDetail(bonus.item, event)
    return
  }
  frontBonusKeys.value.set(model.key, bonus.key)
  if (frontBonusKeys.value.size > 200) frontBonusKeys.value.delete(frontBonusKeys.value.keys().next().value)
  if (hasActiveBonus(model.bonuses)) closeBonusDetail()
}

function sortBonusMembers(members) {
  const coverPriority = member => {
    if (coverOverrideFor(member)) return 4
    if (failedBonusCoverCodes.value.has(bonusCode(member))) return -1
    if (member?.cover_available === false || member?.dlsite_cover_available === false || member?.cover_confirmed_missing === true) return 0
    if (member?.cover_confirmed_available === true) return 3
    if (member?.cover_available === true || member?.dlsite_cover_available === true) return 2
    return bonusCoverUrl(member) ? 1 : 0
  }
  return sortBonusVariants(members, coverPriority)
}

function preferredBonusCollection(item) {
  const members = sortBonusMembers(bonusMembers(item))
  const first = members[0]
  if (!first || members.length < 2) return item
  return {
    ...first,
    _bonus_display_title: bonusDisplayTitle(first),
    _bonus_members: members,
    linked_rjcodes: bonusCodeList({ _bonus_members: members }),
  }
}

function markBonusCoverFailed(item) {
  const first = bonusMembers(item)[0] || item
  failedBonusCoverCodes.value = new Set([...failedBonusCoverCodes.value, bonusCode(first)])
  emit('cover-failed', first)
  if (activeBonusDetail.value && isActiveBonus(item)) {
    activeBonusDetail.value = preferredBonusCollection(activeBonusDetail.value)
  }
}

// 归组、去重与业务标签由后端在分页前计算，视口只处理布局和交互。
const groupedItems = computed(() => safeItems.value.map((item, sourceIndex) => ({
  item,
  bonuses: Array.isArray(item.bonus_display_works) ? item.bonus_display_works : [],
  sourceIndex,
})))

watch(groupedItems, groups => {
  failedBonusImageKeys.value = new Set()
  const activeCodes = new Set(bonusCodeList(activeBonusDetail.value))
  if (!activeCodes.size) return
  for (const group of groups) {
    for (const bonus of group.bonuses || []) {
      if (bonusCodeList(bonus).some(code => activeCodes.has(code))) {
        const refreshed = bonusMembers(activeBonusDetail.value).length > 1
          ? bonusCollections.value.get(group.item)?.value.find(item => item.bonus_kind === bonus.bonus_kind) || bonus
          : bonus
        activeBonusDetail.value = preferredBonusCollection(refreshed)
        return
      }
    }
  }
})

const displayGroups = computed(() => {
  if (props.mode === 'card') return groupedItems.value

  return groupedItems.value.flatMap(group => {
    const groups = [{ ...group, bonuses: [] }]
    for (const [index, bonus] of (group.bonuses || []).entries()) {
      groups.push({
        item: bonus,
        bonuses: [],
        sourceIndex: `${group.sourceIndex}:bonus:${index}`,
      })
    }
    return groups
  })
})
const pagedGroups = computed(() => {
  if (props.serverPaging) return displayGroups.value
  const start = (normalizedPage.value - 1) * normalizedPageSize.value
  return displayGroups.value.slice(start, start + normalizedPageSize.value)
})
// 合集按需计算并保留排序结果，选择和滚动不会重排整页特典。
const bonusCollections = computed(() => {
  const collections = new Map()
  for (const group of pagedGroups.value) {
    if (!group.bonuses.length) continue
    collections.set(group.item, computed(() => {
      const early = [], dmm = []
      for (const member of group.bonuses.flatMap(bonusMembers)) {
        if (shouldDisplayBonus(member)) (member.bonus_kind === 'dmm' ? dmm : early).push(member)
      }
      return [early, dmm].filter(members => members.length).map(groupMembers => {
        const members = sortBonusMembers(groupMembers)
        const first = members[0]
        return {
          ...first,
          title: bonusDisplayTitle(first),
          _bonus_display_title: bonusDisplayTitle(first),
          _bonus_members: members,
          linked_rjcodes: bonusCodeList({ _bonus_members: members }),
        }
      })
    }))
  }
  return collections
})
const isCardMode = computed(() => props.mode === 'card')
const gridGap = computed(() => isCardMode.value ? 10 : 6)
const columnCount = computed(() => {
  if (!isCardMode.value) return 1
  const width = Number(viewportWidth.value || 0)
  if (width <= 0) return 1
  const minCardWidth = width <= 640 ? 152 : 156
  return Math.max(1, Math.floor((width + gridGap.value) / (minCardWidth + gridGap.value)))
})
const columnWidth = computed(() => {
  if (!isCardMode.value) return Number(viewportWidth.value || 0)
  const width = Number(viewportWidth.value || 0)
  const columns = Math.max(1, columnCount.value)
  if (width <= 0) return 156
  return Math.max(152, (width - gridGap.value * (columns - 1)) / columns)
})
const bonusShelfStyle = computed(() => {
  if (!isCardMode.value) return {}
  const width = Math.max(152, Number(columnWidth.value || 156))
  const coverHeight = width * 0.75
  const maxGiftWidth = viewportWidth.value <= 640 ? 76 : 88
  const giftWidth = Math.min(width * 0.39, maxGiftWidth)
  const inset = viewportWidth.value <= 640 ? 7 : 8
  return {
    '--bonus-shelf-top': `${Math.max(inset, Math.round(coverHeight - giftWidth * 0.75 - inset))}px`,
  }
})
const rowCount = computed(() => {
  if (!pagedGroups.value.length) return 0
  return Math.ceil(pagedGroups.value.length / columnCount.value)
})
const itemViewModels = computed(() => pagedGroups.value.map((group, index) => {
  const item = group.item
  const bonuses = Array.isArray(group.bonuses) ? group.bonuses : []
  const itemCodes = bonusCodeList(item)
  const code = String(itemCodes[0] || item?.canonical_rjcode || '').trim()
  const key = itemKey(item, group.sourceIndex ?? index)
  const itemOwned = isCompletionOwned(item)
  const groupOwned = itemOwned || bonuses.some(isCompletionOwned)
  const completionDimmed = props.mode === 'card' && bonuses.length
    ? groupOwned && !itemOwned
    : isStrictTrue(item?.completion_card_dimmed)
  return {
    item,
    bonuses,
    index,
    key,
    code,
    itemOwned,
    groupOwned,
    cornerLabel: props.cornerLabel === '已收录' && !itemOwned ? '' : props.cornerLabel,
    completionDimmed,
    get selected() { return matchesWorkCodeSet(item, props.selectedCodes) },
    get flashed() { return matchesWorkCodeSet(item, props.flashedCodes) },
    get located() { return matchesWorkCodeSet(item, props.locatedCodes) },
    columnIndex: index % Math.max(1, columnCount.value),
  }
}))
const rowViewModels = computed(() => {
  const columns = Math.max(1, columnCount.value)
  const rows = []
  for (let start = 0; start < itemViewModels.value.length; start += columns) {
    rows.push(itemViewModels.value.slice(start, start + columns))
  }
  return rows
})
// 虚拟行进出时复用留在视口里的作品结果，不重复计算特典及封面状态。
const bonusModelCache = new WeakMap()
function getBonusModel(model) {
  if (!bonusModelCache.has(model)) {
    bonusModelCache.set(model, computed(() => bonusCollectionViewModels(model)))
  }
  return bonusModelCache.get(model).value
}
const bonusViewModels = computed(() => new Map(
  renderedViewModels.value.filter(model => model.bonuses.length)
    .map(model => [model.key, getBonusModel(model)]),
))
const usePlainRender = computed(() => viewportWidth.value > 0 && viewportWidth.value <= 640)
const virtualRowHeight = computed(() => {
  if (!isCardMode.value) return viewportWidth.value <= 640 ? 58 : 60
  const coverHeight = Math.round(columnWidth.value * 0.75)
  const bodyHeight = viewportWidth.value <= 640 ? 150 : 164
  return coverHeight + bodyHeight + gridGap.value
})
const virtualOverscan = computed(() => {
  if (!isCardMode.value) return 10
  // 按单侧卡片数量限制缓冲，宽屏至少留一行，避免三行缓冲覆盖整页。
  return Math.max(1, Math.min(3, Math.floor(12 / columnCount.value)))
})
const gridTemplateColumns = computed(() => `repeat(${columnCount.value}, minmax(0, 1fr))`)
// 桌面分页最多一百组；固定行高交给浏览器滚动，不在手势途中重新挂载卡片。
const nativeCardPage = computed(() => isCardMode.value && viewportWidth.value > 640 && rowCount.value > 0
  && pagedGroups.value.length <= 100)

const rowVirtualizer = useVirtualizer(computed(() => ({
  enabled: !nativeCardPage.value && !usePlainRender.value,
  count: rowCount.value,
  getScrollElement: () => scrollRef.value,
  estimateSize: () => virtualRowHeight.value,
  overscan: virtualOverscan.value,
})))

const virtualRows = computed(() => rowVirtualizer.value.getVirtualItems())
const virtualRowSlots = computed(() => nativeCardPage.value
  ? rowViewModels.value.map((_, index) => ({ index, start: index * virtualRowHeight.value, size: virtualRowHeight.value }))
  : virtualRows.value)
const renderedViewModels = computed(() => usePlainRender.value ? itemViewModels.value
  : virtualRowSlots.value.flatMap(row => getRowItems(row.index)))
const visibleImageKeys = computed(() => {
  if (nativeCardPage.value) return []
  if (usePlainRender.value) {
    return itemViewModels.value.filter(item => plainVisibleKeys.value.has(item.key)).flatMap(item => {
      return [item.key, ...(bonusViewModels.value.get(item.key) || []).map(bonus => bonus.key)]
    })
  }
  const keys = []
  const rows = virtualRows.value
  const range = rowVirtualizer.value.range
  const onScreen = row => !range || (row.index >= range.startIndex && row.index <= range.endIndex)
  for (const virtualRow of [...rows.filter(onScreen), ...rows.filter(row => !onScreen(row))]) {
    for (const cell of getRowItems(virtualRow.index)) {
      keys.push(cell.key)
      for (const bonus of bonusViewModels.value.get(cell.key) || []) keys.push(bonus.key)
    }
  }
  return keys
})
// 虚拟器每次滚动都会通知，先用标量拦住总高度不变的更新。
const virtualCanvasHeight = computed(() => nativeCardPage.value ? 'auto' : `${rowVirtualizer.value.getTotalSize()}px`)
const virtualCanvasStyle = computed(() => ({ height: virtualCanvasHeight.value }))
const currentPageModel = computed({
  get: () => normalizedPage.value,
  set: value => {
    const next = Math.min(Math.max(1, Number(value || 1)), pageCount.value)
    if (next !== props.currentPage) emit('update:currentPage', next)
  },
})
const pageSizeModel = computed({
  get: () => normalizedPageSize.value,
  set: value => {
    const next = Number(value)
    if (!Number.isFinite(next) || next <= 0 || next === props.pageSize) return
    emit('update:pageSize', next)
    emit('update:currentPage', 1)
  },
})

function updateViewportWidth() {
  const width = scrollRef.value?.clientWidth || viewportRef.value?.clientWidth || 0
  viewportWidth.value = Math.max(0, Math.round(width))
}

function observePlainCell(element, key) {
  const previous = plainCells.get(key)
  if (previous === element) return
  if (previous) plainImageObserver?.unobserve(previous)
  if (!element) {
    plainCells.delete(key)
    if (plainVisibleKeys.value.has(key)) {
      const next = new Set(plainVisibleKeys.value)
      next.delete(key)
      plainVisibleKeys.value = next
    }
    return
  }
  plainCells.set(key, element)
  element.dataset.imageKey = key
  plainImageObserver ||= new IntersectionObserver(entries => {
    const next = new Set(plainVisibleKeys.value)
    for (const entry of entries) {
      const imageKey = entry.target.dataset.imageKey
      if (entry.isIntersecting) next.add(imageKey)
      else next.delete(imageKey)
    }
    plainVisibleKeys.value = next
  }, { rootMargin: '160px 0px' })
  plainImageObserver.observe(element)
}

function itemKey(item, fallbackIndex) {
  return String(
    item?.canonical_rjcode ||
    item?.source_compare?.work_rjcode ||
    item?.rjcode ||
    fallbackIndex
  )
}

function viewModelForBonus(item, fallbackIndex) {
  const codes = bonusCodeList(item)
  const code = codes[0] || ''
  return {
    item,
    key: itemKey(item, fallbackIndex),
    code,
    selected: matchesWorkCodeSet(item, props.selectedCodes),
    flashed: matchesWorkCodeSet(item, props.flashedCodes),
    located: matchesWorkCodeSet(item, props.locatedCodes),
  }
}

function bonusCode(item) {
  return String(item?.display_rjcode || item?.canonical_rjcode || item?.rjcode || '').trim()
}

function bonusTitle(item) {
  return bonusDisplayTitle(item)
}

function bonusCodeLabel(item) {
  const codes = bonusCodeList(item)
  if (!codes.length) return bonusCode(item)
  return codes.length > 1 ? `${codes[0]} 等 ${codes.length} 个` : codes[0]
}

function bonusReleaseLabel(item) {
  const value = String(item?.release_date || item?.date || item?.release_at || '').trim()
  if (!value) return ''
  const match = value.match(/(\d{4})[-/年](\d{1,2})(?:[-/月](\d{1,2}))?/)
  if (!match) return value
  const month = String(match[2]).padStart(2, '0')
  if (!match[3]) return `${match[1]}/${month}`
  return `${match[1]}/${month}/${String(match[3]).padStart(2, '0')}`
}

function bonusCoverUrl(item) {
  const override = coverOverrideFor(item)
  if (override) return override
  if (item?.dlsite_cover_available === false) return ''
  if (item?.cover_confirmed_missing === true) return ''
  return String(item?.[props.imageField] || item?.image_url || item?.thumb_image_url || '').trim()
}

function normalizeLocalMainImageUrl(value) {
  const url = String(value || '').trim()
  if (!url.includes('/api/circle-completion/cover/')) return ''
  return url.endsWith('_sam.jpg') ? url.replace(/_sam\.jpg$/i, '.jpg') : url
}

function hasBonusImageFailed(key) {
  return failedBonusImageKeys.value.has(String(key || ''))
}

function onBonusCoverLoad(event, key) {
  delete event.currentTarget.dataset.mainFallback
  markImageSettled(key, { url: event.currentTarget.currentSrc || event.currentTarget.src })
}

function onBonusCoverError(event, item, key) {
  const image = event.currentTarget
  const mainCover = bonusMainCoverUrl(item)
  if (mainCover && image.dataset.mainFallback !== '1') {
    image.dataset.mainFallback = '1'
    image.src = mainCover
    return
  }

  markBonusCoverFailed(item)
  if (bonusCode(preferredBonusCollection(item)) !== bonusCode(item)) {
    markImageSettled(key)
    return
  }
  const normalizedKey = String(key || '')
  if (normalizedKey) {
    const failed = new Set(failedBonusImageKeys.value)
    failed.add(normalizedKey)
    failedBonusImageKeys.value = failed
  }
  markImageSettled(key)
}

function buildDlsiteImageUrl(rjcode, variant = 'main') {
  const normalized = normalizeRjcode(rjcode)
  const match = normalized.match(/^RJ(\d{6}|\d{8})$/)
  if (!match) return ''
  const number = Number(match[1])
  const folderUpper = (Math.floor(number / 1000) + 1) * 1000
  const folder = match[1].length === 8
    ? `RJ${String(folderUpper).padStart(8, '0')}`
    : `RJ${String(folderUpper).padStart(6, '0')}`
  const suffix = variant === 'sam' ? '_img_sam.jpg' : '_img_main.jpg'
  return `https://img.dlsite.jp/modpub/images2/work/doujin/${folder}/${normalized}${suffix}`
}

function normalizeDlsiteMainImageUrl(value) {
  const url = String(value || '').trim()
  if (!url) return ''
  if (url.includes('/resize/images2/') && url.endsWith('_img_main_240x240.jpg')) {
    return url
      .replace('https://img.dlsite.jp/resize/images2/', 'https://img.dlsite.jp/modpub/images2/')
      .replace('_img_main_240x240.jpg', '_img_main.jpg')
  }
  if (url.includes('/modpub/images2/') && url.endsWith('_img_sam.jpg')) {
    return url.replace('_img_sam.jpg', '_img_main.jpg')
  }
  return url
}

function bonusMainCoverUrl(item) {
  const override = coverOverrideFor(item)
  if (override) return override
  if (item?.dlsite_cover_available === false) return ''
  if (item?.cover_confirmed_missing === true) return ''
  if (item?.cover_available === false) return ''
  const localMain = normalizeLocalMainImageUrl(item?.image_url)
  if (localMain) return localMain
  const localThumb = normalizeLocalMainImageUrl(item?.thumb_image_url || item?.[props.imageField])
  if (localThumb) return localThumb
  const storedMain = normalizeDlsiteMainImageUrl(item?.image_url)
  if (storedMain && !storedMain.includes('/api/circle-completion/cover/')) return storedMain
  const storedThumb = normalizeDlsiteMainImageUrl(item?.thumb_image_url || item?.[props.imageField])
  if (storedThumb && !storedThumb.includes('/api/circle-completion/cover/')) return storedThumb
  return buildDlsiteImageUrl(bonusCode(item), 'main')
}

function handleActiveBonusDetailCoverError() {
  if (activeBonusDetail.value) markBonusCoverFailed(activeBonusDetail.value)
}

function getRowItems(rowIndex) {
  return rowViewModels.value[rowIndex] || []
}

function virtualRowMemo(row) {
  const cells = getRowItems(row.index)
  const memo = [
    cells, row.start, row.size, props.mode, props.imageField, columnCount.value,
    gridTemplateColumns.value, gridGap.value, !nativeCardPage.value && motionActive.value, bonusShelfStyle.value,
    activeBonusDetail.value, activeBonusDetailCover.value, failedBonusImageKeys.value,
  ]
  if (!isCardMode.value) {
    memo.push(props.selectedCodes, props.flashedCodes, props.locatedCodes, activeImageKeys.value)
  }
  for (const cell of cells) {
    const bonuses = bonusViewModels.value.get(cell.key)
    memo.push(
      cell.selected, cell.flashed, cell.located,
      isImageActive(cell.key), resolvedImageUrl(cell.key),
      coverOverrideFor(cell.item), isCoverFetching(cell.item),
      bonuses,
      frontBonus(cell, bonuses)?.key,
    )
    for (const bonus of bonuses || []) memo.push(isImageActive(bonus.key), resolvedImageUrl(bonus.key))
  }
  return memo
}

function isImageActive(key) {
  if (nativeCardPage.value) return true
  const normalized = String(key || '')
  return (activeImageKeys.value.has(normalized)
    && activeImageSignatures.get(normalized) === imageSignatures.value.get(normalized))
}

function bonusCollectionKey(viewModel, collection) {
  return `${viewModel.key}:bonus:${collection.bonus_kind || 'early'}`
}

const imageSignatureCache = new WeakMap()
function getImageSignatures(model) {
  if (!imageSignatureCache.has(model)) {
    imageSignatureCache.set(model, computed(() => {
      const item = model.item
      const cover = JSON.stringify([
        props.mode, item[props.imageField], item.remote_image_url,
        item.display_rjcode, item.canonical_rjcode, coverOverrideFor(item),
      ])
      const collections = bonusCollections.value.get(item)?.value || []
      return { cover, bonuses: collections.map(collection => [bonusCollectionKey(model, collection), bonusCoverUrl(collection)]) }
    }))
  }
  return imageSignatureCache.get(model).value
}

const imageSignatures = computed(() => {
  const result = new Map()
  for (const model of renderedViewModels.value) {
    const { cover, bonuses } = getImageSignatures(model)
    result.set(model.key, cover)
    for (const [key, signature] of bonuses) result.set(key, signature)
  }
  return result
})

function resolvedImageUrl(key) {
  const entry = settledImages.get(String(key || ''))
  return entry && entry.signature === imageSignatures.value.get(key) ? entry.url : ''
}

function releaseImageSlot(key) {
  const normalized = String(key || '')
  const timer = imageLoadTimers.get(normalized)
  if (timer) window.clearTimeout(timer)
  imageLoadTimers.delete(normalized)
  loadingImageKeys.delete(normalized)
  scheduleImagePump()
}

function markImageSettled(key, result = null) {
  const normalized = String(key || '')
  const signature = imageSignatures.value.get(normalized)
  if (result?.url && signature !== undefined) {
    settledImages.delete(normalized)
    settledImages.set(normalized, { signature, url: result.url })
    while (settledImages.size > 512) settledImages.delete(settledImages.keys().next().value)
  }
  if (loadingImageKeys.has(normalized)) releaseImageSlot(normalized)
}

function scheduleImagePump() {
  if (imagePumpFrame !== null) return
  imagePumpFrame = requestAnimationFrame(() => {
    imagePumpFrame = null
    pumpImageQueue()
  })
}

function pumpImageQueue() {
  // 连续滚动仍可加载封面，缩小并发避免解码挤占输入和绘制。
  const limit = viewportScrolling.value ? 2 : MAX_ACTIVE_IMAGES
  const visible = new Set(visibleImageKeys.value.map(key => String(key || '')))
  const signatures = imageSignatures.value
  const active = new Set([...activeImageKeys.value].filter(key => visible.has(key)
    && activeImageSignatures.get(key) === signatures.get(key)))
  for (const key of loadingImageKeys) {
    if (visible.has(key) && activeImageSignatures.get(key) === signatures.get(key)) continue
    window.clearTimeout(imageLoadTimers.get(key))
    imageLoadTimers.delete(key)
    loadingImageKeys.delete(key)
  }
  // 每次按当前可见顺序领槽，反向滚动时不会继续优先处理上一方向的缓冲行。
  for (const key of visible) {
    if (resolvedImageUrl(key)) {
      active.add(key)
      continue
    }
    if (!key || active.has(key) || loadingImageKeys.size >= limit) continue
    active.add(key)
    loadingImageKeys.add(key)
    imageLoadTimers.set(key, window.setTimeout(() => releaseImageSlot(key), 1600))
  }
  // 一个动画帧只发布一次，且集合未变化时不触发整个视口重渲染。
  const previous = activeImageKeys.value
  let signaturesChanged = false
  for (const key of activeImageSignatures.keys()) {
    if (!active.has(key)) activeImageSignatures.delete(key)
  }
  for (const key of active) {
    if (activeImageSignatures.get(key) !== signatures.get(key)) signaturesChanged = true
    activeImageSignatures.set(key, signatures.get(key))
  }
  if (signaturesChanged || previous.size !== active.size || [...active].some(key => !previous.has(key))) {
    activeImageKeys.value = active
  }
}

function enqueueVisibleImages() {
  scheduleImagePump()
}

function triggerViewportMotion() {
  motionActive.value = false
  if (motionTimer) {
    window.clearTimeout(motionTimer)
    motionTimer = null
  }
  requestAnimationFrame(() => {
    motionActive.value = true
    motionTimer = window.setTimeout(() => {
      motionActive.value = false
      motionTimer = null
    }, 360)
  })
}

function handleViewportScroll() {
  if (scrollIdleTimer !== null) window.clearTimeout(scrollIdleTimer)
  if (!viewportScrolling.value && isCardMode.value) {
    muteCardHover(viewportRef.value?.querySelector('.work-card:hover'))
  }
  viewportScrolling.value = true
  scrollIdleTimer = window.setTimeout(endViewportScroll, 120)
}

function muteCardHover(card) {
  const next = card && viewportRef.value?.contains(card) ? card : null
  if (mutedHoverCard === next) return
  // 悬浮样式只与指针下的卡片有关，滚动时不重算整个作品区。
  mutedHoverCard?.removeAttribute('data-scroll-hover-muted')
  next?.setAttribute('data-scroll-hover-muted', '')
  mutedHoverCard = next
}

function handleScrollPointerOver(event) {
  if (viewportScrolling.value && event.pointerType !== 'touch') {
    muteCardHover(event.target?.closest?.('.work-card'))
  }
}

function resetViewportScroll() {
  if (scrollIdleTimer !== null) window.clearTimeout(scrollIdleTimer)
  scrollIdleTimer = null
  muteCardHover(null)
  viewportScrolling.value = false
}

function endViewportScroll() {
  resetViewportScroll()
  scheduleImagePump()
}

watch(scrollRef, endViewportScroll)

watch(usePlainRender, (plain, _, onCleanup) => {
  if (!plain) return
  // 窄屏由页面外层滚动，只监听包含当前作品视口的滚动事件。
  const onPageScroll = (event) => {
    if (viewportRef.value && event.target?.contains?.(viewportRef.value)) handleViewportScroll()
  }
  window.addEventListener('scroll', onPageScroll, { capture: true, passive: true })
  onCleanup(() => window.removeEventListener('scroll', onPageScroll, true))
})

function scrollToTop(options = {}) {
  nextTick(() => {
    if (nativeCardPage.value) {
      if (scrollRef.value) scrollRef.value.scrollTop = 0
      return
    }
    rowVirtualizer.value.scrollToOffset(0)
    if (options.measure !== false) rowVirtualizer.value.measure()
  })
}

const locatedIndex = computed(() => {
  if (!props.locatedCodes?.size) return -1
  return pagedGroups.value.findIndex(group =>
    matchesWorkCodeSet(group.item, props.locatedCodes)
    || group.bonuses.some(bonus => matchesWorkCodeSet(bonus, props.locatedCodes)),
  )
})
const locatedPosition = computed(() => {
  if (locatedIndex.value < 0 || viewportWidth.value <= 0) return ''
  return [normalizedPage.value, props.mode, usePlainRender.value, columnCount.value, locatedIndex.value, ...props.locatedCodes].join(':')
})

watch(locatedPosition, async (position) => {
  if (!position) return
  // 等待切页置顶和布局更新完成，再滚动；目标行可能尚未被虚拟器渲染。
  await nextTick()
  if (position !== locatedPosition.value) return
  const index = locatedIndex.value
  if (!usePlainRender.value && !nativeCardPage.value) {
    rowVirtualizer.value.scrollToIndex(Math.floor(index / columnCount.value), { align: 'center' })
    await nextTick()
    if (position !== locatedPosition.value) return
  }
  viewportRef.value?.querySelector(`[data-work-index="${index}"]`)
    ?.scrollIntoView({ block: nativeCardPage.value ? 'center' : 'nearest', inline: 'nearest', behavior: 'instant' })
}, { flush: 'post', immediate: true })

watch(pageCount, (count) => {
  if (props.currentPage > count) emit('update:currentPage', count)
})

watch(
  () => [props.mode, props.pageSize, columnCount.value, totalItems.value].join(':'),
  () => {
    scrollToTop()
    triggerViewportMotion()
  },
)

watch(
  () => props.currentPage,
  () => {
    scrollToTop({ measure: !props.serverPaging })
    triggerViewportMotion()
  },
)

watch(virtualRowHeight, () => {
  nextTick(() => rowVirtualizer.value.measure())
})

watch([visibleImageKeys, imageSignatures], () => {
  enqueueVisibleImages()
}, { immediate: true })

watch(viewportRef, (element, previous) => {
  if (previous) resizeObserver?.unobserve?.(previous)
  updateViewportWidth()
  if (!element) return
  resizeObserver ||= new ResizeObserver(() => {
    const previousWidth = viewportWidth.value
    updateViewportWidth()
    if (viewportWidth.value !== previousWidth) nextTick(() => rowVirtualizer.value.measure())
  })
  resizeObserver.observe(element)
}, { flush: 'post' })

onMounted(() => {
  updateViewportWidth()
  triggerViewportMotion()
})

onBeforeUnmount(() => {
  plainImageObserver?.disconnect()
  plainCells.clear()
  if (imagePumpFrame !== null) cancelAnimationFrame(imagePumpFrame)
  imagePumpFrame = null
  if (motionTimer) {
    window.clearTimeout(motionTimer)
    motionTimer = null
  }
  resetViewportScroll()
  for (const timer of imageLoadTimers.values()) {
    window.clearTimeout(timer)
  }
  imageLoadTimers.clear()
  resizeObserver?.disconnect()
  resizeObserver = null
})
</script>

<template>
  <section
    ref="viewportRef"
    class="circle-work-viewport"
    :class="`is-${mode}`"
    :data-circle-scrolling="viewportScrolling ? '' : undefined"
    @pointerover="handleScrollPointerOver"
  >
    <div v-if="!totalItems" class="circle-work-empty">
      <slot name="empty">
        <span>{{ emptyText }}</span>
      </slot>
    </div>
    <template v-else>
      <div v-if="usePlainRender" class="circle-work-plain" :class="[`is-${mode}`]" :style="{ gridTemplateColumns }">
        <div
          v-for="viewModel in itemViewModels"
          :ref="element => observePlainCell(element, viewModel.key)"
          :key="viewModel.key"
          :data-work-index="viewModel.index"
          class="circle-work-plain-cell"
          :class="[`is-${mode}`, {
            'is-motion-active': motionActive,
            'is-detail-active': hasActiveBonus(viewModel.bonuses),
            'is-left-edge': viewModel.index % Math.max(1, columnCount) === 0,
            'is-right-edge': viewModel.index % Math.max(1, columnCount) === Math.max(1, columnCount) - 1,
            'is-right-half': viewModel.index % Math.max(1, columnCount) >= Math.floor(Math.max(1, columnCount) / 2),
          }]"
          :style="{ '--cell-index': viewModel.index % Math.max(1, columnCount) }"
        >
          <div
            class="circle-work-bundle"
            :class="[`is-${mode}`, { 'has-bonus': viewModel.bonuses.length, 'is-detail-active': hasActiveBonus(viewModel.bonuses) }]"
            :style="bonusShelfStyle"
          >
            <WorkCard
              v-if="mode === 'card'"
              :item="viewModel.item"
              :card-index="0"
              :selected="viewModel.selected"
              :selection-pulse-index="viewModel.index"
              :status-flash="viewModel.flashed"
              :locate-flash="viewModel.located"
              :completion-dimmed="shouldDimWorkCard(viewModel)"
              :corner-label="viewModel.cornerLabel"
              :image-active="isImageActive(viewModel.key)"
              :resolved-cover-url="resolvedImageUrl(viewModel.key)"
              :cover-url-override="coverOverrideFor(viewModel.item)"
              :cover-fetching="isCoverFetching(viewModel.item)"
              @select="(item, event) => emit('select', item, event)"
              @preview="emit('preview', $event)"
              @reimport="emit('reimport', $event)"
              @contextmenu="(item, event) => emit('contextmenu', item, event)"
              @external-search="emit('external-search', $event)"
              @image-failed="emit('cover-failed', $event)"
              @retry-cover="emit('ensure-cover', $event, { force: true })"
              @image-settled="markImageSettled(viewModel.key, $event)"
            />
            <div v-if="mode === 'card' && bonusViewModels.get(viewModel.key)?.length" class="circle-bonus-shelf is-card"
              :class="{ 'is-stacked': bonusViewModels.get(viewModel.key).length > 1 }">
              <button
                v-for="bonusViewModel in bonusViewModels.get(viewModel.key)"
                :key="bonusViewModel.key"
                type="button"
                class="circle-bonus-gift"
                :class="{
                  'is-selected': bonusViewModel.selected,
                  'status-flash': bonusViewModel.flashed,
                  'locate-flash': bonusViewModel.located,
                  'is-dimmed': shouldDimBonusCard(bonusViewModel),
                  'is-dmm': bonusViewModel.item.bonus_kind === 'dmm',
                  'is-rear': isRearBonus(viewModel, bonusViewModel),
                }"
                :title="isRearBonus(viewModel, bonusViewModel) ? `切换到${bonusKindLabel(bonusViewModel.item, true)}` : bonusTitle(bonusViewModel.item)"
                @click.stop="activateBonus(viewModel, bonusViewModel, $event)"
                @contextmenu.prevent.stop="emit('contextmenu', bonusActionItem(bonusViewModel.item, 'select'), $event)"
              >
                <span class="circle-bonus-gift-cover">
                  <img
                    v-if="isImageActive(bonusViewModel.key) && !hasBonusImageFailed(bonusViewModel.key) && bonusCoverUrl(bonusViewModel.item)"
                    :src="resolvedImageUrl(bonusViewModel.key) || bonusCoverUrl(bonusViewModel.item)"
                    loading="lazy"
                    decoding="async"
                    fetchpriority="low"
                    referrerpolicy="no-referrer"
                    @load="onBonusCoverLoad($event, bonusViewModel.key)"
                    @error="onBonusCoverError($event, bonusViewModel.item, bonusViewModel.key)"
                  />
                  <Gift v-else :size="16" />
                </span>
                <span class="circle-bonus-gift-badge">{{ bonusKindLabel(bonusViewModel.item, bonusViewModels.get(viewModel.key).length > 1) }}</span>
                <Layers2 v-if="isRearBonus(viewModel, bonusViewModel)" class="circle-bonus-rear-icon" :size="11" aria-hidden="true" />
              </button>
            </div>
            <article
              v-if="mode === 'card' && activeBonusDetail && hasActiveBonus(viewModel.bonuses)"
              class="circle-bonus-detail-card is-card-inline"
              @click.stop
            >
              <button type="button" class="circle-bonus-detail-close" title="关闭" @click.stop="closeBonusDetail">×</button>
              <div class="circle-bonus-detail-media">
                <div class="circle-bonus-detail-cover">
                  <img
                    v-if="activeBonusDetailCover"
                    :src="activeBonusDetailCover"
                    loading="eager"
                    decoding="async"
                    referrerpolicy="no-referrer"
                    @error="handleActiveBonusDetailCoverError"
                  />
                  <Gift v-else :size="38" />
                  <span class="circle-bonus-detail-badge">{{ bonusKindLabel(activeBonusDetail) }}</span>
                </div>
                <div class="circle-bonus-detail-tags">
                  <span class="circle-bonus-detail-tag" :class="bonusOwnedTagClass(activeBonusDetail)">{{ bonusOwnedLabel(activeBonusDetail) }}</span>
                  <span class="circle-bonus-detail-tag" :class="bonusDownloadTagClass(activeBonusDetail)">{{ bonusDownloadLabel(activeBonusDetail) }}</span>
                </div>
                <div class="circle-bonus-detail-linked">
                  <span>特典 · {{ bonusCodeLabel(activeBonusDetail) }}</span>
                  <span v-if="bonusReleaseLabel(activeBonusDetail)" class="circle-bonus-detail-release">
                    <Calendar :size="11" />{{ bonusReleaseLabel(activeBonusDetail) }}
                  </span>
                </div>
              </div>
              <div class="circle-bonus-detail-body">
                <h3 class="circle-bonus-detail-title">{{ bonusTitle(activeBonusDetail) }}</h3>
                <div class="circle-bonus-detail-cv" :class="{ 'is-empty': !bonusCvLabel(activeBonusDetail) }">{{ bonusCvLabel(activeBonusDetail) }}</div>
                <div v-if="hasLocalDownloadReadyBonus(activeBonusDetail) || canDownloadBonus(activeBonusDetail)" class="circle-bonus-detail-actions">
                  <button
                    v-if="hasLocalDownloadReadyBonus(activeBonusDetail)"
                    type="button"
                    class="circle-bonus-detail-action import"
                    @click.stop="handleBonusAction(activeBonusDetail)"
                  >
                    入库
                  </button>
                  <button
                    v-if="canDownloadBonus(activeBonusDetail)"
                    type="button"
                    class="circle-bonus-detail-action preview"
                    @click.stop="previewBonus(activeBonusDetail)"
                  >
                    预览
                  </button>
                </div>
              </div>
            </article>
            <template v-if="mode === 'list'">
              <WorkListRow
                :item="viewModel.item"
                :row-index="0"
                :selected="viewModel.selected"
                :status-flash="viewModel.flashed"
                :locate-flash="viewModel.located"
                :image-field="imageField"
                :corner-label="viewModel.cornerLabel"
                :image-active="isImageActive(viewModel.key)"
                :resolved-cover-url="resolvedImageUrl(viewModel.key)"
                :cover-url-override="coverOverrideFor(viewModel.item)"
                :cover-fetching="isCoverFetching(viewModel.item)"
                @select="forwardRowSelect"
                @preview="forwardRowPreview($event, viewModel.item)"
                @reimport="forwardRowReimport($event)"
                @contextmenu="forwardRowContextMenu"
                @external-search="forwardRowExternalSearch"
                @image-failed="emit('cover-failed', $event)"
                @retry-cover="emit('ensure-cover', $event, { force: true })"
                @image-settled="markImageSettled(viewModel.key, $event)"
              />
              <div v-if="viewModel.bonuses.length" class="circle-bonus-shelf is-list">
                <div
                  v-for="(bonus, bonusIndex) in viewModel.bonuses"
                  :key="itemKey(bonus, `${viewModel.key}:bonus:${bonusIndex}`)"
                  role="button"
                  tabindex="0"
                  class="circle-bonus-gift is-row"
                  :class="{
                    'is-selected': viewModelForBonus(bonus, `${viewModel.key}:bonus:${bonusIndex}`).selected,
                    'status-flash': viewModelForBonus(bonus, `${viewModel.key}:bonus:${bonusIndex}`).flashed,
                    'locate-flash': viewModelForBonus(bonus, `${viewModel.key}:bonus:${bonusIndex}`).located,
                    'is-dimmed': shouldDimBonusCard(viewModelForBonus(bonus, `${viewModel.key}:bonus:${bonusIndex}`)),
                  }"
                  @click.stop="openBonusDetail(bonus, $event)"
                  @contextmenu.prevent.stop="emit('contextmenu', bonusActionItem(bonus, 'select'), $event)"
                  @keydown.enter.stop.prevent="openBonusDetail(bonus, $event)"
                  @keydown.space.stop.prevent="openBonusDetail(bonus, $event)"
                >
                  <span class="circle-bonus-gift-cover">
                    <img
                      v-if="isImageActive(itemKey(bonus, `${viewModel.key}:bonus:${bonusIndex}`)) && !hasBonusImageFailed(itemKey(bonus, `${viewModel.key}:bonus:${bonusIndex}`)) && bonusCoverUrl(bonus)"
                      :src="bonusCoverUrl(bonus)"
                      loading="lazy"
                      decoding="async"
                      fetchpriority="low"
                      referrerpolicy="no-referrer"
                      @load="onBonusCoverLoad($event, itemKey(bonus, `${viewModel.key}:bonus:${bonusIndex}`))"
                      @error="onBonusCoverError($event, bonus, itemKey(bonus, `${viewModel.key}:bonus:${bonusIndex}`))"
                    />
                    <Gift v-else :size="15" />
                  </span>
                  <span class="circle-bonus-gift-main">
                    <span class="circle-bonus-gift-kicker"><Gift :size="10" />特典</span>
                    <span class="circle-bonus-gift-title">{{ bonusTitle(bonus) }}</span>
                    <span class="circle-bonus-gift-code">{{ bonusCodeLabel(bonus) }}</span>
                  </span>
                  <span class="circle-bonus-gift-actions">
                    <button
                      v-if="hasLocalDownloadReadyBonus(bonus)"
                      type="button"
                      class="circle-bonus-mini-action import"
                      title="入库"
                      @click.stop="handleBonusAction(bonus)"
                    >
                      <PackageCheck :size="12" />
                    </button>
                    <button
                      v-else-if="canDownloadBonus(bonus)"
                      type="button"
                      class="circle-bonus-mini-action download"
                      title="下载"
                      @click.stop="handleBonusAction(bonus)"
                    >
                      下载
                    </button>
                  </span>
                </div>
              </div>
              <article
                v-if="activeBonusDetail && hasActiveBonus(viewModel.bonuses)"
                class="circle-bonus-detail-card is-list-inline"
                @click.stop
              >
                <button type="button" class="circle-bonus-detail-close" title="关闭" @click.stop="closeBonusDetail">×</button>
                <div class="circle-bonus-detail-media">
                  <div class="circle-bonus-detail-cover">
                    <img
                      v-if="activeBonusDetailCover"
                      :src="activeBonusDetailCover"
                    loading="eager"
                    decoding="async"
                    referrerpolicy="no-referrer"
                    @error="handleActiveBonusDetailCoverError"
                    />
                    <Gift v-else :size="38" />
                    <span class="circle-bonus-detail-badge">{{ bonusKindLabel(activeBonusDetail) }}</span>
                  </div>
                  <div class="circle-bonus-detail-tags">
                    <span class="circle-bonus-detail-tag" :class="bonusOwnedTagClass(activeBonusDetail)">{{ bonusOwnedLabel(activeBonusDetail) }}</span>
                    <span class="circle-bonus-detail-tag" :class="bonusDownloadTagClass(activeBonusDetail)">{{ bonusDownloadLabel(activeBonusDetail) }}</span>
                  </div>
                  <div class="circle-bonus-detail-linked">
                    <span>特典 · {{ bonusCodeLabel(activeBonusDetail) }}</span>
                    <span v-if="bonusReleaseLabel(activeBonusDetail)" class="circle-bonus-detail-release">
                      <Calendar :size="11" />{{ bonusReleaseLabel(activeBonusDetail) }}
                    </span>
                  </div>
                </div>
                <div class="circle-bonus-detail-body">
                  <h3 class="circle-bonus-detail-title">{{ bonusTitle(activeBonusDetail) }}</h3>
                  <div class="circle-bonus-detail-cv" :class="{ 'is-empty': !bonusCvLabel(activeBonusDetail) }">{{ bonusCvLabel(activeBonusDetail) }}</div>
                  <div v-if="hasLocalDownloadReadyBonus(activeBonusDetail) || canDownloadBonus(activeBonusDetail)" class="circle-bonus-detail-actions">
                    <button
                      v-if="hasLocalDownloadReadyBonus(activeBonusDetail)"
                      type="button"
                      class="circle-bonus-detail-action import"
                      @click.stop="handleBonusAction(activeBonusDetail)"
                    >
                      入库
                    </button>
                    <button
                      v-if="canDownloadBonus(activeBonusDetail)"
                      type="button"
                      class="circle-bonus-detail-action preview"
                      @click.stop="previewBonus(activeBonusDetail)"
                    >
                      预览
                    </button>
                  </div>
                </div>
              </article>
            </template>
          </div>
        </div>
      </div>

      <div
        v-else
        ref="scrollRef"
        class="circle-work-scroll"
        :class="{ 'is-native-card-scroll': nativeCardPage }"
        @scroll.passive="handleViewportScroll"
      >
        <div class="circle-work-virtual-canvas" :class="{ 'is-native-page': nativeCardPage }" :style="virtualCanvasStyle">
          <div
            v-for="virtualRow in virtualRowSlots"
            :key="virtualRow.index"
            v-memo="virtualRowMemo(virtualRow)"
            class="circle-work-virtual-row"
            :class="[`is-${mode}`, { 'is-detail-active': getRowItems(virtualRow.index).some(cell => hasActiveBonus(cell.bonuses)) }]"
            :style="{
              height: `${virtualRow.size}px`,
              transform: nativeCardPage ? undefined : `translateY(${virtualRow.start}px)`,
              gridTemplateColumns,
              gap: `${gridGap}px`,
            }"
          >
            <div
              v-for="cell in getRowItems(virtualRow.index)"
              :key="cell.key"
              :data-work-index="cell.index"
              class="circle-work-virtual-cell"
              :class="[`is-${mode}`, {
                'is-motion-active': !nativeCardPage && motionActive,
                'is-detail-active': hasActiveBonus(cell.bonuses),
                'is-left-edge': cell.columnIndex === 0,
                'is-right-edge': cell.columnIndex === Math.max(1, columnCount) - 1,
                'is-right-half': cell.columnIndex >= Math.floor(Math.max(1, columnCount) / 2),
              }]"
              :style="{ '--cell-index': cell.columnIndex }"
            >
              <div
                class="circle-work-bundle"
                :class="[`is-${mode}`, { 'has-bonus': cell.bonuses.length, 'is-detail-active': hasActiveBonus(cell.bonuses) }]"
                :style="bonusShelfStyle"
              >
                <WorkCard
                  v-if="mode === 'card'"
                  :item="cell.item"
                  :card-index="0"
                  :selected="cell.selected"
                  :selection-pulse-index="cell.index"
                  :status-flash="cell.flashed"
                  :locate-flash="cell.located"
                  :completion-dimmed="shouldDimWorkCard(cell)"
                  :corner-label="cell.cornerLabel"
                  :image-active="isImageActive(cell.key)"
                  :resolved-cover-url="resolvedImageUrl(cell.key)"
                  :cover-url-override="coverOverrideFor(cell.item)"
                  :cover-fetching="isCoverFetching(cell.item)"
                  @select="(item, event) => emit('select', item, event)"
                  @preview="emit('preview', $event)"
                  @reimport="emit('reimport', $event)"
                  @contextmenu="(item, event) => emit('contextmenu', item, event)"
                  @external-search="emit('external-search', $event)"
                  @image-failed="emit('cover-failed', $event)"
                  @retry-cover="emit('ensure-cover', $event, { force: true })"
                  @image-settled="markImageSettled(cell.key, $event)"
                />
                <div v-if="mode === 'card' && bonusViewModels.get(cell.key)?.length" class="circle-bonus-shelf is-card"
                  :class="{ 'is-stacked': bonusViewModels.get(cell.key).length > 1 }">
                  <button
                    v-for="bonusViewModel in bonusViewModels.get(cell.key)"
                    :key="bonusViewModel.key"
                    type="button"
                    class="circle-bonus-gift"
                    :class="{
                      'is-selected': bonusViewModel.selected,
                      'status-flash': bonusViewModel.flashed,
                      'locate-flash': bonusViewModel.located,
                      'is-dimmed': shouldDimBonusCard(bonusViewModel),
                      'is-dmm': bonusViewModel.item.bonus_kind === 'dmm',
                      'is-rear': isRearBonus(cell, bonusViewModel),
                    }"
                    :title="isRearBonus(cell, bonusViewModel) ? `切换到${bonusKindLabel(bonusViewModel.item, true)}` : bonusTitle(bonusViewModel.item)"
                    @click.stop="activateBonus(cell, bonusViewModel, $event)"
                    @contextmenu.prevent.stop="emit('contextmenu', bonusActionItem(bonusViewModel.item, 'select'), $event)"
                  >
                    <span class="circle-bonus-gift-cover">
                      <img
                        v-if="isImageActive(bonusViewModel.key) && !hasBonusImageFailed(bonusViewModel.key) && bonusCoverUrl(bonusViewModel.item)"
                        :src="resolvedImageUrl(bonusViewModel.key) || bonusCoverUrl(bonusViewModel.item)"
                        loading="lazy"
                        decoding="async"
                        fetchpriority="low"
                        referrerpolicy="no-referrer"
                        @load="onBonusCoverLoad($event, bonusViewModel.key)"
                        @error="onBonusCoverError($event, bonusViewModel.item, bonusViewModel.key)"
                      />
                      <Gift v-else :size="16" />
                    </span>
                    <span class="circle-bonus-gift-badge">{{ bonusKindLabel(bonusViewModel.item, bonusViewModels.get(cell.key).length > 1) }}</span>
                    <Layers2 v-if="isRearBonus(cell, bonusViewModel)" class="circle-bonus-rear-icon" :size="11" aria-hidden="true" />
                  </button>
                </div>
                <article
                  v-if="mode === 'card' && activeBonusDetail && hasActiveBonus(cell.bonuses)"
                  class="circle-bonus-detail-card is-card-inline"
                  @click.stop
                >
                  <button type="button" class="circle-bonus-detail-close" title="关闭" @click.stop="closeBonusDetail">×</button>
                  <div class="circle-bonus-detail-media">
                    <div class="circle-bonus-detail-cover">
                      <img
                        v-if="activeBonusDetailCover"
                        :src="activeBonusDetailCover"
                        loading="eager"
                        decoding="async"
                        referrerpolicy="no-referrer"
                        @error="handleActiveBonusDetailCoverError"
                      />
                      <Gift v-else :size="38" />
                      <span class="circle-bonus-detail-badge">{{ bonusKindLabel(activeBonusDetail) }}</span>
                    </div>
                    <div class="circle-bonus-detail-tags">
                      <span class="circle-bonus-detail-tag" :class="bonusOwnedTagClass(activeBonusDetail)">{{ bonusOwnedLabel(activeBonusDetail) }}</span>
                      <span class="circle-bonus-detail-tag" :class="bonusDownloadTagClass(activeBonusDetail)">{{ bonusDownloadLabel(activeBonusDetail) }}</span>
                    </div>
                    <div class="circle-bonus-detail-linked">
                      <span>特典 · {{ bonusCodeLabel(activeBonusDetail) }}</span>
                      <span v-if="bonusReleaseLabel(activeBonusDetail)" class="circle-bonus-detail-release">
                        <Calendar :size="11" />{{ bonusReleaseLabel(activeBonusDetail) }}
                      </span>
                    </div>
                  </div>
                  <div class="circle-bonus-detail-body">
                    <h3 class="circle-bonus-detail-title">{{ bonusTitle(activeBonusDetail) }}</h3>
                    <div class="circle-bonus-detail-cv" :class="{ 'is-empty': !bonusCvLabel(activeBonusDetail) }">{{ bonusCvLabel(activeBonusDetail) }}</div>
                    <div v-if="hasLocalDownloadReadyBonus(activeBonusDetail) || canDownloadBonus(activeBonusDetail)" class="circle-bonus-detail-actions">
                      <button
                        v-if="hasLocalDownloadReadyBonus(activeBonusDetail)"
                        type="button"
                        class="circle-bonus-detail-action import"
                        @click.stop="handleBonusAction(activeBonusDetail)"
                      >
                        入库
                      </button>
                      <button
                        v-if="canDownloadBonus(activeBonusDetail)"
                        type="button"
                        class="circle-bonus-detail-action preview"
                        @click.stop="previewBonus(activeBonusDetail)"
                      >
                        预览
                      </button>
                    </div>
                  </div>
                </article>
                <template v-if="mode === 'list'">
                  <WorkListRow
                    :item="cell.item"
                    :row-index="0"
                    :selected="cell.selected"
                    :status-flash="cell.flashed"
                    :locate-flash="cell.located"
                    :image-field="imageField"
                    :corner-label="cell.cornerLabel"
                    :image-active="isImageActive(cell.key)"
                    :resolved-cover-url="resolvedImageUrl(cell.key)"
                    :cover-url-override="coverOverrideFor(cell.item)"
                    :cover-fetching="isCoverFetching(cell.item)"
                    @select="forwardRowSelect"
                    @preview="forwardRowPreview($event, cell.item)"
                    @reimport="forwardRowReimport($event)"
                    @contextmenu="forwardRowContextMenu"
                    @external-search="forwardRowExternalSearch"
                    @image-failed="emit('cover-failed', $event)"
                    @retry-cover="emit('ensure-cover', $event, { force: true })"
                    @image-settled="markImageSettled(cell.key, $event)"
                  />
                  <div v-if="cell.bonuses.length" class="circle-bonus-shelf is-list">
                    <div
                      v-for="(bonus, bonusIndex) in cell.bonuses"
                      :key="itemKey(bonus, `${cell.key}:bonus:${bonusIndex}`)"
                      role="button"
                      tabindex="0"
                      class="circle-bonus-gift is-row"
                      :class="{
                        'is-selected': viewModelForBonus(bonus, `${cell.key}:bonus:${bonusIndex}`).selected,
                        'status-flash': viewModelForBonus(bonus, `${cell.key}:bonus:${bonusIndex}`).flashed,
                        'locate-flash': viewModelForBonus(bonus, `${cell.key}:bonus:${bonusIndex}`).located,
                        'is-dimmed': shouldDimBonusCard(viewModelForBonus(bonus, `${cell.key}:bonus:${bonusIndex}`)),
                      }"
                      @click.stop="openBonusDetail(bonus, $event)"
                      @contextmenu.prevent.stop="emit('contextmenu', bonusActionItem(bonus, 'select'), $event)"
                      @keydown.enter.stop.prevent="openBonusDetail(bonus, $event)"
                      @keydown.space.stop.prevent="openBonusDetail(bonus, $event)"
                    >
                      <span class="circle-bonus-gift-cover">
                        <img
                          v-if="isImageActive(itemKey(bonus, `${cell.key}:bonus:${bonusIndex}`)) && !hasBonusImageFailed(itemKey(bonus, `${cell.key}:bonus:${bonusIndex}`)) && bonusCoverUrl(bonus)"
                          :src="bonusCoverUrl(bonus)"
                          loading="lazy"
                          decoding="async"
                          fetchpriority="low"
                          referrerpolicy="no-referrer"
                          @load="onBonusCoverLoad($event, itemKey(bonus, `${cell.key}:bonus:${bonusIndex}`))"
                          @error="onBonusCoverError($event, bonus, itemKey(bonus, `${cell.key}:bonus:${bonusIndex}`))"
                        />
                        <Gift v-else :size="15" />
                      </span>
                      <span class="circle-bonus-gift-main">
                        <span class="circle-bonus-gift-kicker"><Gift :size="10" />特典</span>
                        <span class="circle-bonus-gift-title">{{ bonusTitle(bonus) }}</span>
                        <span class="circle-bonus-gift-code">{{ bonusCodeLabel(bonus) }}</span>
                      </span>
                      <span class="circle-bonus-gift-actions">
                        <button
                          v-if="hasLocalDownloadReadyBonus(bonus)"
                          type="button"
                          class="circle-bonus-mini-action import"
                          title="入库"
                          @click.stop="handleBonusAction(bonus)"
                        >
                          <PackageCheck :size="12" />
                        </button>
                        <button
                          v-else-if="canDownloadBonus(bonus)"
                          type="button"
                          class="circle-bonus-mini-action download"
                          title="下载"
                          @click.stop="handleBonusAction(bonus)"
                        >
                          下载
                        </button>
                      </span>
                    </div>
                  </div>
                  <article
                    v-if="activeBonusDetail && hasActiveBonus(cell.bonuses)"
                    class="circle-bonus-detail-card is-list-inline"
                    @click.stop
                  >
                    <button type="button" class="circle-bonus-detail-close" title="关闭" @click.stop="closeBonusDetail">×</button>
                    <div class="circle-bonus-detail-media">
                      <div class="circle-bonus-detail-cover">
                        <img
                          v-if="activeBonusDetailCover"
                          :src="activeBonusDetailCover"
                        loading="eager"
                        decoding="async"
                        referrerpolicy="no-referrer"
                        @error="handleActiveBonusDetailCoverError"
                        />
                        <Gift v-else :size="38" />
                        <span class="circle-bonus-detail-badge">{{ bonusKindLabel(activeBonusDetail) }}</span>
                      </div>
                      <div class="circle-bonus-detail-tags">
                        <span class="circle-bonus-detail-tag" :class="bonusOwnedTagClass(activeBonusDetail)">{{ bonusOwnedLabel(activeBonusDetail) }}</span>
                        <span class="circle-bonus-detail-tag" :class="bonusDownloadTagClass(activeBonusDetail)">{{ bonusDownloadLabel(activeBonusDetail) }}</span>
                      </div>
                      <div class="circle-bonus-detail-linked">
                        <span>特典 · {{ bonusCodeLabel(activeBonusDetail) }}</span>
                        <span v-if="bonusReleaseLabel(activeBonusDetail)" class="circle-bonus-detail-release">
                          <Calendar :size="11" />{{ bonusReleaseLabel(activeBonusDetail) }}
                        </span>
                      </div>
                    </div>
                    <div class="circle-bonus-detail-body">
                      <h3 class="circle-bonus-detail-title">{{ bonusTitle(activeBonusDetail) }}</h3>
                      <div class="circle-bonus-detail-cv" :class="{ 'is-empty': !bonusCvLabel(activeBonusDetail) }">{{ bonusCvLabel(activeBonusDetail) }}</div>
                      <div v-if="hasLocalDownloadReadyBonus(activeBonusDetail) || canDownloadBonus(activeBonusDetail)" class="circle-bonus-detail-actions">
                        <button
                          v-if="hasLocalDownloadReadyBonus(activeBonusDetail)"
                          type="button"
                          class="circle-bonus-detail-action import"
                          @click.stop="handleBonusAction(activeBonusDetail)"
                        >
                          入库
                        </button>
                        <button
                          v-if="canDownloadBonus(activeBonusDetail)"
                          type="button"
                          class="circle-bonus-detail-action preview"
                          @click.stop="previewBonus(activeBonusDetail)"
                        >
                          预览
                        </button>
                      </div>
                    </div>
                  </article>
                </template>
              </div>
            </div>
          </div>
        </div>
      </div>

      <div class="works-pager km-pagination-wrap">
        <el-pagination
          v-model:current-page="currentPageModel"
          v-model:page-size="pageSizeModel"
          :page-sizes="pageSizes"
          :total="totalItems"
          :aria-label="`${pagerLabel}分页`"
          layout="total, sizes, prev, pager, next, jumper"
          popper-class="km-pagination-size-popper"
          background
        />
      </div>
    </template>
  </section>
</template>

<style scoped>
.circle-work-viewport {
  position: relative;
  z-index: 0;
  display: flex;
  flex-direction: column;
  flex: 1;
  min-height: 0;
  gap: 10px;
}

.circle-work-scroll {
  flex: 1;
  min-height: 280px;
  overflow-y: auto;
  overflow-x: hidden;
  scrollbar-width: none;
  -ms-overflow-style: none;
  contain: layout paint;
}

.circle-work-scroll::-webkit-scrollbar {
  width: 0;
  height: 0;
  display: none;
}

.circle-work-virtual-canvas {
  position: relative;
  width: 100%;
}

.circle-work-virtual-row {
  position: absolute;
  top: 0;
  left: 0;
  width: 100%;
  display: grid;
  box-sizing: border-box;
  z-index: 0;
}

.circle-work-virtual-row.is-detail-active {
  z-index: 30;
}

.is-native-page > .circle-work-virtual-row {
  position: relative;
}

/* 把滚动内容作为一层移动，悬浮、选中及状态反馈仍由原卡片绘制。 */
.is-native-card-scroll {
  will-change: transform;
}

.is-native-page :deep(.work-card:not(:hover, .selected, .locate-flash, .status-flash)) {
  transform: none;
}

.circle-work-virtual-row.is-card {
  align-items: stretch;
}

.circle-work-virtual-row.is-list {
  display: block;
}

.circle-work-virtual-cell,
.circle-work-plain-cell {
  position: relative;
  min-width: 0;
  min-height: 0;
  overflow: visible;
  z-index: 0;
}

.circle-work-virtual-cell.is-detail-active,
.circle-work-plain-cell.is-detail-active {
  z-index: 40;
}

.circle-work-virtual-cell.is-motion-active,
.circle-work-plain-cell.is-motion-active {
  animation: viewportCellEntrance 260ms cubic-bezier(.22, 1, .36, 1) both;
  animation-delay: calc(var(--cell-index, 0) * 24ms);
}

.circle-work-virtual-cell.is-card {
  height: calc(100% - 10px);
}

.circle-work-virtual-cell.is-list {
  height: calc(100% - 6px);
}

.circle-work-plain {
  flex: 0 0 auto;
  min-height: 0;
}

.circle-work-plain.is-card {
  display: grid;
  gap: 8px;
  align-items: stretch;
}

.circle-work-plain.is-list {
  display: flex;
  flex-direction: column;
  gap: 6px;
}

.circle-work-plain-cell.is-card {
  min-height: 278px;
  content-visibility: auto;
  contain-intrinsic-size: auto 300px;
}

.circle-work-plain-cell.is-list {
  content-visibility: auto;
  contain-intrinsic-size: auto 60px;
}

.circle-work-bundle {
  position: relative;
  min-width: 0;
  overflow: visible;
  z-index: 0;
}

.circle-work-bundle.is-detail-active {
  z-index: 50;
}

.circle-work-bundle.is-card {
  height: 100%;
  display: grid;
  grid-template-rows: minmax(0, 1fr) auto;
  gap: 0;
}

.circle-work-bundle.is-list {
  display: flex;
  flex-direction: column;
  gap: 5px;
}

.circle-bonus-shelf {
  position: relative;
  min-width: 0;
}

.circle-bonus-shelf.is-card {
  position: absolute;
  top: var(--bonus-shelf-top, 72px);
  right: 9px;
  z-index: 8;
  width: min(39%, 88px);
  display: grid;
  gap: 5px;
  padding: 0;
  pointer-events: none;
}

.circle-bonus-shelf.is-list {
  margin: -3px 0 4px 50px;
  display: grid;
  gap: 4px;
}

.circle-bonus-shelf.is-card.is-stacked {
  isolation: isolate;
  aspect-ratio: 4 / 3;
}

.circle-bonus-shelf.is-stacked > .circle-bonus-gift {
  position: absolute;
  inset: 0;
  z-index: 2;
  background: var(--circle-surface-soft, #e8eef6);
  transition: transform .3s cubic-bezier(.22, .8, .28, 1), box-shadow .2s ease;
}

.circle-bonus-shelf.is-stacked > .circle-bonus-gift.is-rear {
  z-index: 1;
  transform: translate(-18px, -14px);
}

.circle-bonus-shelf.is-stacked > .circle-bonus-gift.is-rear:hover {
  transform: translate(-21px, -16px) scale(1.02);
}

.circle-bonus-shelf.is-stacked > .circle-bonus-gift.is-rear:active {
  transform: translate(-18px, -14px) scale(.96);
}

.circle-bonus-shelf.is-stacked > .circle-bonus-gift.is-rear .circle-bonus-gift-badge {
  inset: 0 5px auto auto;
  padding: 1px 4px;
}

.circle-bonus-rear-icon {
  position: absolute;
  z-index: 3;
  left: 3px;
  top: 45%;
  color: #fff;
  filter: drop-shadow(0 1px 2px #172334);
  pointer-events: none;
}

@media (prefers-reduced-motion: reduce) {
  .circle-bonus-shelf.is-stacked > .circle-bonus-gift {
    transition: none;
  }
}
.circle-bonus-shelf.is-stacked .circle-bonus-gift-badge,
.circle-bonus-gift.is-dmm .circle-bonus-gift-badge {
  padding: 2px 4px;
  background: #5b430b;
  -webkit-text-stroke: 0;
  white-space: nowrap;
}

.circle-bonus-gift.is-dmm .circle-bonus-gift-badge {
  background: #17324d;
}

.circle-bonus-gift {
  min-width: 0;
  position: relative;
  display: block;
  padding: 0;
  border: 1px solid color-mix(in srgb, var(--circle-tag-primary, #3478f6) 34%, transparent);
  border-radius: 12px;
  background: color-mix(in srgb, var(--circle-surface, #ffffff) 88%, transparent);
  color: var(--circle-text, #334155);
  cursor: pointer;
  overflow: hidden;
  aspect-ratio: 4 / 3;
  box-shadow:
    0 10px 24px color-mix(in srgb, var(--circle-shadow, rgba(31, 53, 84, 0.20)) 72%, transparent),
    inset 0 1px 0 rgba(255, 255, 255, 0.42);
  pointer-events: auto;
  transition:
    transform .2s cubic-bezier(.34, 1.56, .64, 1),
    border-color .18s ease,
    box-shadow .18s ease,
    background .18s ease;
}

.circle-bonus-gift:hover {
  transform: translateY(-2px) scale(1.035);
  border-color: color-mix(in srgb, var(--circle-tag-primary, #3478f6) 52%, transparent);
  box-shadow:
    0 16px 28px color-mix(in srgb, var(--circle-tag-primary, #3478f6) 18%, transparent),
    0 8px 18px color-mix(in srgb, var(--circle-shadow, rgba(31, 53, 84, 0.20)) 52%, transparent);
}

.circle-bonus-shelf.is-card .circle-bonus-gift {
  overflow: visible;
  isolation: isolate;
  border-color: color-mix(in srgb, #f6d365 26%, transparent);
  background: transparent;
  box-shadow:
    0 0 7px rgba(251, 191, 36, 0.20),
    0 0 12px rgba(251, 191, 36, 0.08),
    0 10px 24px color-mix(in srgb, var(--circle-shadow, rgba(31, 53, 84, 0.20)) 60%, transparent),
    inset 0 1px 0 rgba(255, 255, 255, 0.42);
}

.circle-bonus-shelf.is-card .circle-bonus-gift::before {
  content: '';
  position: absolute;
  inset: -2px;
  z-index: -1;
  border-radius: 14px;
  pointer-events: none;
  border: 0;
  background:
    radial-gradient(ellipse at 78% 8%, rgba(255, 236, 153, 0.42), rgba(250, 204, 21, 0.22) 22%, transparent 54%),
    radial-gradient(ellipse at 16% 92%, rgba(250, 204, 21, 0.26), transparent 58%),
    radial-gradient(circle at 54% 18%, rgba(255, 255, 255, 0.30), transparent 13%);
  background-size: 120% 120%, 120% 120%, 100% 100%;
  box-shadow: 0 0 10px rgba(250, 204, 21, 0.18);
  opacity: 0.62;
  filter: blur(0.5px);
}

.circle-bonus-shelf.is-card .circle-bonus-gift::after {
  content: '';
  position: absolute;
  inset: 0;
  z-index: 2;
  border-radius: inherit;
  pointer-events: none;
  background:
    radial-gradient(circle at 82% 18%, rgba(255, 244, 179, 0.28), transparent 22%),
    linear-gradient(115deg, transparent 0%, rgba(255, 236, 153, 0.00) 35%, rgba(255, 236, 153, 0.28) 49%, rgba(255, 236, 153, 0.00) 63%, transparent 100%);
  opacity: 0.62;
}

/* 金色标记常显；只有用户指向的特典需要持续绘制光晕。 */
@media (hover: hover) {
  .circle-bonus-shelf.is-card .circle-bonus-gift:hover::before {
    animation: bonusGiftRareHalo 2.8s ease-in-out infinite;
  }
  .circle-bonus-shelf.is-card .circle-bonus-gift:hover::after {
    animation: bonusGiftSoftGleam 2.9s ease-in-out infinite;
  }
}

.circle-bonus-shelf.is-card .circle-bonus-gift:hover {
  border-color: color-mix(in srgb, #facc15 42%, transparent);
  animation-play-state: paused;
  box-shadow:
    0 0 10px rgba(251, 191, 36, 0.28),
    0 0 16px rgba(251, 191, 36, 0.12),
    0 14px 26px color-mix(in srgb, var(--circle-shadow, rgba(31, 53, 84, 0.20)) 55%, transparent);
}

.circle-bonus-shelf.is-card .circle-bonus-gift.is-dimmed {
  filter: grayscale(1) saturate(0.28) brightness(0.86) contrast(1.04);
  opacity: 1;
  border-color: color-mix(in srgb, var(--circle-border, #94a3b8) 44%, transparent);
  box-shadow:
    0 6px 14px rgba(15, 23, 42, 0.16),
    inset 0 1px 0 rgba(255, 255, 255, 0.22);
}

.circle-bonus-shelf.is-card .circle-bonus-gift.is-dimmed::before {
  opacity: 0.16;
  filter: grayscale(1) blur(0.5px);
}

.circle-bonus-shelf.is-card .circle-bonus-gift.is-dimmed::after {
  opacity: 0.18;
  filter: grayscale(1);
}

.circle-bonus-shelf.is-card .circle-bonus-gift.is-dimmed:hover {
  filter: grayscale(1) saturate(0.34) brightness(0.9) contrast(1.04);
  box-shadow:
    0 8px 16px rgba(15, 23, 42, 0.18),
    inset 0 1px 0 rgba(255, 255, 255, 0.24);
}

.circle-bonus-gift:active {
  transform: scale(0.985);
}

.circle-bonus-gift.is-row {
  width: 100%;
  height: 40px;
  aspect-ratio: auto;
  display: grid;
  grid-template-columns: 30px minmax(0, 1fr) auto;
  grid-template-rows: none;
  align-items: center;
  padding: 4px 5px;
  border-radius: 7px;
  box-shadow: none;
}

.circle-bonus-gift.is-selected {
  border-color: color-mix(in srgb, var(--circle-tag-primary, #3478f6) 46%, transparent);
  box-shadow: 0 0 0 2px color-mix(in srgb, var(--circle-tag-primary, #3478f6) 10%, transparent);
}

.circle-bonus-shelf.is-card .circle-bonus-gift.is-selected {
  border-color: color-mix(in srgb, #facc15 46%, var(--circle-tag-primary, #3478f6) 10%);
  box-shadow:
    0 0 16px rgba(251, 191, 36, 0.32),
    0 0 26px rgba(251, 191, 36, 0.16);
}

.circle-bonus-gift.status-flash {
  animation: bonusGiftFlash .5s ease;
}

.circle-bonus-gift.locate-flash {
  animation: bonusGiftLocateFlash 2.4s cubic-bezier(.22, 1, .36, 1);
}

.circle-bonus-gift-cover {
  position: relative;
  z-index: 1;
  width: 100%;
  height: 100%;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  overflow: hidden;
  border-radius: inherit;
  border: 0;
  background: color-mix(in srgb, var(--circle-surface-soft, #f8fafc) 92%, transparent);
  color: var(--circle-text-muted, #6d8bb5);
}

.circle-bonus-gift.is-row .circle-bonus-gift-cover {
  width: 30px;
  height: 30px;
  border-radius: 6px;
  border: 1px solid color-mix(in srgb, var(--circle-border, #e2e8f0) 90%, transparent);
}

.circle-bonus-shelf.is-card .circle-bonus-gift-cover {
  position: absolute;
  inset: 0;
  width: auto;
  height: auto;
  background: transparent;
}

.circle-bonus-gift-cover img {
  width: 100%;
  height: 100%;
  object-fit: cover;
  display: block;
}

.circle-bonus-gift-badge {
  position: absolute;
  right: 5px;
  bottom: 5px;
  z-index: 3;
  max-width: calc(100% - 10px);
  padding: 0;
  border-radius: 999px;
  background: transparent;
  color: rgba(255, 255, 255, 0.98);
  font-size: 9px;
  font-weight: 900;
  line-height: 1.15;
  letter-spacing: 0;
  -webkit-text-stroke: 0.35px rgba(15, 23, 42, 0.72);
  text-shadow:
    0 1px 2px rgba(15, 23, 42, 0.88),
    0 0 6px rgba(15, 23, 42, 0.45);
  box-shadow: none;
}

.circle-bonus-gift-main {
  min-width: 0;
  display: grid;
  grid-template-columns: minmax(0, 1fr) auto;
  grid-template-rows: auto auto;
  align-items: start;
  gap: 3px 5px;
}

.circle-bonus-gift.is-row .circle-bonus-gift-main {
  grid-template-columns: auto minmax(0, 1fr);
  grid-template-rows: none;
  align-items: center;
}

.circle-bonus-gift-kicker {
  display: inline-flex;
  align-items: center;
  gap: 3px;
  width: fit-content;
  max-width: 100%;
  padding: 0 4px;
  border-radius: 5px;
  background: color-mix(in srgb, var(--circle-tag-primary, #3478f6) 8%, transparent);
  color: var(--circle-tag-primary, #3478f6);
  font-size: 9px;
  font-weight: 900;
  line-height: 15px;
  white-space: nowrap;
}

.circle-bonus-gift-title {
  grid-column: 1 / -1;
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  color: var(--circle-text-strong, #1f3554);
  font-size: 10px;
  font-weight: 800;
  line-height: 16px;
}

.circle-bonus-gift.is-row .circle-bonus-gift-title {
  grid-column: auto;
}

.circle-bonus-gift-code {
  display: none;
  color: var(--circle-text-muted, #6d8bb5);
  font-size: 9px;
  font-weight: 700;
  line-height: 12px;
}

.circle-bonus-gift-actions {
  grid-column: 2;
  grid-row: 1;
  display: inline-flex;
  align-items: center;
  justify-content: flex-end;
  gap: 4px;
}

.circle-bonus-gift.is-row .circle-bonus-gift-actions {
  grid-column: auto;
  grid-row: auto;
}

.circle-bonus-mini-action {
  min-width: 22px;
  height: 22px;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  padding: 0 5px;
  border: 1px solid color-mix(in srgb, var(--circle-border, #e2e8f0) 82%, transparent);
  border-radius: 6px;
  background: color-mix(in srgb, var(--circle-surface-soft, #f8fafc) 88%, transparent);
  color: var(--circle-text-muted, #6d8bb5);
  font-size: 10px;
  font-weight: 800;
  line-height: 1;
  cursor: pointer;
  transition:
    transform .2s cubic-bezier(.34, 1.56, .64, 1),
    border-color .18s ease,
    background .18s ease;
}

.circle-bonus-mini-action:hover {
  transform: translateY(-2px) scale(1.02);
  border-color: color-mix(in srgb, var(--circle-tag-primary, #3478f6) 30%, transparent);
  background: color-mix(in srgb, var(--circle-tag-primary, #3478f6) 8%, transparent);
  color: var(--circle-tag-primary, #3478f6);
}

.circle-bonus-mini-action:active {
  transform: scale(0.96);
}

.circle-bonus-mini-action.import {
  border-color: color-mix(in srgb, var(--circle-tag-success, #16a34a) 24%, transparent);
  background: color-mix(in srgb, var(--circle-tag-success, #16a34a) 8%, transparent);
  color: var(--circle-tag-success, #16a34a);
}

.circle-bonus-mini-action.download {
  border-color: color-mix(in srgb, var(--circle-tag-primary, #3478f6) 24%, transparent);
  background: color-mix(in srgb, var(--circle-tag-primary, #3478f6) 8%, transparent);
  color: var(--circle-tag-primary, #3478f6);
}

.circle-bonus-detail-card {
  position: absolute;
  z-index: 60;
  top: 10px;
  left: 10px;
  width: min(360px, calc(100% + 210px), calc(100vw - 42px));
  display: grid;
  grid-template-columns: minmax(132px, 1.06fr) minmax(118px, .94fr);
  overflow: hidden;
  border: 1px solid color-mix(in srgb, var(--circle-border, #e2e8f0) 72%, transparent);
  border-radius: 14px;
  background: color-mix(in srgb, var(--circle-surface, #ffffff) 96%, transparent);
  color: var(--circle-text, #334155);
  box-shadow:
    0 18px 46px rgba(15, 23, 42, 0.22),
    0 5px 18px rgba(15, 23, 42, 0.08),
    inset 0 1px 0 rgba(255, 255, 255, 0.50);
  transform-origin: top left;
  animation: bonusDetailIn .18s cubic-bezier(.22, 1, .36, 1) both;
}

.circle-work-virtual-cell.is-right-half .circle-bonus-detail-card.is-card-inline,
.circle-work-plain-cell.is-right-half .circle-bonus-detail-card.is-card-inline {
  right: 10px;
  left: auto;
  transform-origin: top right;
}

.circle-bonus-detail-card.is-list-inline {
  position: relative;
  top: auto;
  right: auto;
  left: auto;
  width: min(520px, calc(100% - 50px));
  margin: 0 0 8px 50px;
  grid-template-columns: 180px minmax(0, 1fr);
  transform-origin: top left;
}

.circle-bonus-detail-close {
  position: absolute;
  top: 8px;
  right: 8px;
  z-index: 2;
  width: 24px;
  height: 24px;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  border: 1px solid rgba(148, 163, 184, 0.34);
  border-radius: 999px;
  background: rgba(15, 23, 42, 0.62);
  color: #fff;
  font-size: 16px;
  line-height: 1;
  cursor: pointer;
  transition: all .2s cubic-bezier(.34, 1.56, .64, 1);
}

.circle-bonus-detail-close:hover {
  transform: translateY(-1px) scale(1.04);
}

.circle-bonus-detail-media {
  min-width: 0;
  display: flex;
  flex-direction: column;
  background: color-mix(in srgb, var(--circle-surface-soft, #f8fafc) 94%, transparent);
}

.circle-bonus-detail-cover {
  position: relative;
  aspect-ratio: 4 / 3;
  display: flex;
  align-items: center;
  justify-content: center;
  overflow: hidden;
  background: color-mix(in srgb, var(--circle-surface-soft, #f8fafc) 94%, transparent);
  color: var(--circle-text-muted, #6d8bb5);
}

.circle-bonus-detail-cover img {
  width: 100%;
  height: 100%;
  object-fit: contain;
  display: block;
}

.circle-bonus-detail-badge {
  position: absolute;
  left: 9px;
  bottom: 9px;
  padding: 4px 8px;
  border-radius: 999px;
  background: rgba(15, 23, 42, 0.70);
  color: #fff;
  font-size: 11px;
  font-weight: 900;
}

.circle-bonus-detail-tags {
  min-height: 32px;
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 6px;
  padding: 8px 10px 5px;
}

.circle-bonus-detail-tag {
  height: 19px;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  min-width: 0;
  padding: 0 7px;
  border: 1px solid var(--circle-chip-border, rgba(226, 232, 240, 0.86));
  border-radius: 5px;
  background: var(--circle-chip-bg, rgba(248, 250, 252, 0.72));
  color: var(--circle-text-subtle, #8a97a8);
  font-size: 9px;
  font-weight: 750;
  line-height: 1;
  letter-spacing: 0.02em;
  white-space: nowrap;
}

.circle-bonus-detail-tag.is-primary {
  border-color: color-mix(in srgb, var(--circle-tag-primary, #416fae) 22%, transparent);
  background: color-mix(in srgb, var(--circle-tag-primary, #416fae) 8%, transparent);
  color: var(--circle-tag-primary, #416fae);
}

.circle-bonus-detail-tag.is-success {
  border-color: color-mix(in srgb, var(--circle-tag-success, #247348) 22%, transparent);
  background: color-mix(in srgb, var(--circle-tag-success, #247348) 8%, transparent);
  color: var(--circle-tag-success, #247348);
}

.circle-bonus-detail-tag.is-danger {
  border-color: color-mix(in srgb, var(--circle-tag-danger, #c2412d) 22%, transparent);
  background: color-mix(in srgb, var(--circle-tag-danger, #c2412d) 8%, transparent);
  color: var(--circle-tag-danger, #c2412d);
}

.circle-bonus-detail-tag.is-disabled {
  border-color: var(--circle-chip-border, rgba(226, 232, 240, 0.86));
  background: var(--circle-chip-bg, rgba(248, 250, 252, 0.72));
  color: var(--circle-text-subtle, #8a97a8);
}

.circle-bonus-detail-linked {
  min-width: 0;
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 5px;
  padding: 0 10px 10px;
  color: var(--circle-text-muted, #6d8bb5);
  font-size: 10px;
  font-weight: 800;
  line-height: 1.2;
}

.circle-bonus-detail-linked > span:first-child {
  min-width: 0;
  max-width: 100%;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.circle-bonus-detail-release {
  display: inline-flex;
  align-items: center;
  gap: 3px;
  min-width: 0;
  white-space: nowrap;
}

.circle-bonus-detail-body {
  min-width: 0;
  display: flex;
  flex-direction: column;
  gap: 7px;
  padding: 25px 14px 13px;
}

.circle-bonus-detail-title {
  margin: 0;
  color: var(--circle-text-strong, #1f3554);
  font-size: 13px;
  font-weight: 900;
  line-height: 1.38;
  display: -webkit-box;
  overflow: hidden;
  -webkit-line-clamp: 4;
  -webkit-box-orient: vertical;
}

.circle-bonus-detail-cv {
  height: 14px;
  color: #0ea5e9;
  -webkit-text-fill-color: currentColor;
  font-size: 9px;
  font-weight: 500;
  line-height: 14px;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.circle-bonus-detail-cv.is-empty {
  visibility: hidden;
}

.circle-bonus-detail-actions {
  display: flex;
  align-items: center;
  justify-content: stretch;
  gap: 6px;
  width: 100%;
  margin-top: auto;
}

.circle-bonus-detail-action {
  flex: 1;
  min-width: 0;
  height: 30px;
  padding: 0 10px;
  border: 1px solid color-mix(in srgb, var(--circle-text-muted, #64748b) 26%, transparent);
  border-radius: 8px;
  background: color-mix(in srgb, var(--circle-surface, #ffffff) 58%, transparent);
  color: var(--circle-text, #334155);
  font-size: 12px;
  font-weight: 900;
  cursor: pointer;
  transition: all .2s cubic-bezier(.34, 1.56, .64, 1);
}

.circle-bonus-detail-action:hover {
  transform: translateY(-2px) scale(1.02);
  border-color: color-mix(in srgb, var(--circle-text, #334155) 32%, transparent);
  background: color-mix(in srgb, var(--circle-text, #334155) 7%, var(--circle-surface, #ffffff));
  color: var(--circle-text-strong, #1f2937);
}

.circle-bonus-detail-action:active {
  transform: scale(0.96);
}

.circle-bonus-detail-action.import {
  border-color: color-mix(in srgb, var(--circle-success, #247348) 24%, transparent);
  background: color-mix(in srgb, var(--circle-success, #247348) 7%, var(--circle-surface, #ffffff));
  color: var(--circle-success, #247348);
}

.circle-bonus-detail-action.import:hover {
  border-color: color-mix(in srgb, var(--circle-success, #16653d) 34%, transparent);
  background: color-mix(in srgb, var(--circle-success, #247348) 10%, var(--circle-surface, #ffffff));
  color: var(--circle-success, #16653d);
}

@keyframes bonusGiftFlash {
  0%, 100% { background: color-mix(in srgb, var(--circle-surface, #ffffff) 86%, transparent); }
  45% {
    background: color-mix(in srgb, var(--circle-tag-primary, #3478f6) 8%, var(--circle-surface, #ffffff));
    border-color: color-mix(in srgb, var(--circle-tag-primary, #3478f6) 40%, transparent);
  }
}

@keyframes bonusGiftLocateFlash {
  0% {
    transform: translateX(-3px);
    box-shadow: 0 0 0 0 color-mix(in srgb, var(--circle-tag-primary, #3478f6) 24%, transparent);
  }
  28% {
    transform: translateX(0);
    box-shadow:
      0 0 0 5px color-mix(in srgb, var(--circle-tag-primary, #3478f6) 12%, transparent),
      0 10px 20px color-mix(in srgb, var(--circle-tag-primary, #3478f6) 12%, transparent);
  }
  100% {
    transform: translateX(0);
  }
}

@keyframes bonusDetailIn {
  from {
    opacity: 0;
    transform: translateY(-4px) scale(0.96);
  }
  to {
    opacity: 1;
    transform: translateY(0) scale(1);
  }
}

@keyframes bonusGiftSoftGleam {
  0%,
  100% {
    opacity: 0.36;
    transform: translateX(-16%) rotate(-1deg);
  }
  50% {
    opacity: 0.84;
    transform: translateX(16%) rotate(1deg);
  }
}

@keyframes bonusGiftCardBreath {
  0%,
  100% {
    border-color: color-mix(in srgb, #f6d365 22%, transparent);
    box-shadow:
      0 0 6px rgba(251, 191, 36, 0.16),
      0 0 10px rgba(251, 191, 36, 0.06),
      0 10px 24px color-mix(in srgb, var(--circle-shadow, rgba(31, 53, 84, 0.20)) 60%, transparent),
      inset 0 1px 0 rgba(255, 255, 255, 0.42);
  }
  48% {
    border-color: color-mix(in srgb, #facc15 46%, transparent);
    box-shadow:
      0 0 11px rgba(251, 191, 36, 0.32),
      0 0 18px rgba(251, 191, 36, 0.14),
      0 10px 24px color-mix(in srgb, var(--circle-shadow, rgba(31, 53, 84, 0.20)) 60%, transparent),
      inset 0 1px 0 rgba(255, 255, 255, 0.52);
  }
}

@keyframes bonusGiftRareHalo {
  0%,
  100% {
    opacity: 0.50;
    transform: scale(0.998);
    background-position:
      50% 50%,
      50% 50%,
      45% 18%;
  }
  50% {
    opacity: 0.82;
    transform: scale(1.004);
    background-position:
      54% 46%,
      46% 54%,
      62% 14%;
  }
}

:global(html.kikoerumanager-dark .circle-bonus-shelf.is-card),
:global(body.kikoerumanager-dark .circle-bonus-shelf.is-card),
:global(html.kikoerumanager-dark .circle-bonus-shelf.is-list),
:global(body.kikoerumanager-dark .circle-bonus-shelf.is-list) {
  border-color: rgba(148, 163, 184, 0.20);
  background: transparent;
}

:global(html.kikoerumanager-dark .circle-bonus-gift-kicker),
:global(body.kikoerumanager-dark .circle-bonus-gift-kicker) {
  background: rgba(37, 99, 235, 0.20);
  color: #93c5fd;
}

:global(html.kikoerumanager-dark .circle-bonus-gift),
:global(body.kikoerumanager-dark .circle-bonus-gift) {
  border-color: rgba(148, 163, 184, 0.20);
  background: rgba(15, 23, 42, 0.84);
  color: rgba(226, 232, 240, 0.88);
}

:global(html.kikoerumanager-dark .circle-bonus-shelf.is-card .circle-bonus-gift),
:global(body.kikoerumanager-dark .circle-bonus-shelf.is-card .circle-bonus-gift) {
  border-color: rgba(250, 204, 21, 0.30);
  box-shadow:
    0 0 8px rgba(250, 204, 21, 0.22),
    0 0 14px rgba(250, 204, 21, 0.10),
    0 10px 24px rgba(0, 0, 0, 0.34);
}

:global(html.kikoerumanager-dark .circle-bonus-shelf.is-card .circle-bonus-gift::before),
:global(body.kikoerumanager-dark .circle-bonus-shelf.is-card .circle-bonus-gift::before) {
  background:
    radial-gradient(ellipse at 78% 8%, rgba(254, 240, 138, 0.46), rgba(250, 204, 21, 0.24) 22%, transparent 54%),
    radial-gradient(ellipse at 16% 92%, rgba(250, 204, 21, 0.30), transparent 58%),
    radial-gradient(circle at 54% 18%, rgba(255, 255, 255, 0.32), transparent 13%);
  background-size: 120% 120%, 120% 120%, 100% 100%;
  box-shadow: 0 0 11px rgba(250, 204, 21, 0.20);
}

:global(html.kikoerumanager-dark .circle-bonus-shelf.is-card .circle-bonus-gift),
:global(body.kikoerumanager-dark .circle-bonus-shelf.is-card .circle-bonus-gift),
:global(html.kikoerumanager-dark .circle-bonus-shelf.is-card .circle-bonus-gift-cover),
:global(body.kikoerumanager-dark .circle-bonus-shelf.is-card .circle-bonus-gift-cover) {
  background: transparent;
}

:global(html.kikoerumanager-dark .circle-bonus-gift-title),
:global(body.kikoerumanager-dark .circle-bonus-gift-title) {
  color: rgba(248, 250, 252, 0.92);
}

:global(html.kikoerumanager-dark .circle-bonus-gift-code),
:global(body.kikoerumanager-dark .circle-bonus-gift-code) {
  color: rgba(203, 213, 225, 0.74);
}

:global(html.kikoerumanager-dark .circle-bonus-gift-cover),
:global(body.kikoerumanager-dark .circle-bonus-gift-cover),
:global(html.kikoerumanager-dark .circle-bonus-mini-action),
:global(body.kikoerumanager-dark .circle-bonus-mini-action) {
  border-color: rgba(148, 163, 184, 0.20);
  background: rgba(30, 41, 59, 0.74);
  color: rgba(203, 213, 225, 0.78);
}

:global(html.kikoerumanager-dark .circle-bonus-mini-action.import),
:global(body.kikoerumanager-dark .circle-bonus-mini-action.import) {
  border-color: rgba(52, 211, 153, 0.42);
  background: rgba(5, 150, 105, 0.20);
  color: #6ee7b7;
}

:global(html.kikoerumanager-dark .circle-bonus-detail-card),
:global(body.kikoerumanager-dark .circle-bonus-detail-card) {
  border-color: rgba(255, 255, 255, 0.14);
  background: linear-gradient(180deg, rgba(34, 36, 40, 0.98) 0%, rgba(24, 25, 29, 0.98) 100%);
  color: rgba(226, 232, 240, 0.88);
  box-shadow:
    0 18px 46px rgba(0, 0, 0, 0.34),
    0 5px 18px rgba(0, 0, 0, 0.22),
    inset 0 1px 0 rgba(255, 255, 255, 0.06);
}

:global(html.kikoerumanager-dark .circle-bonus-detail-cover),
:global(body.kikoerumanager-dark .circle-bonus-detail-cover) {
  background: #141519;
}

:global(html.kikoerumanager-dark .circle-bonus-detail-media),
:global(body.kikoerumanager-dark .circle-bonus-detail-media) {
  background: #18191d;
}

:global(html.kikoerumanager-dark .circle-bonus-detail-tag.is-primary),
:global(body.kikoerumanager-dark .circle-bonus-detail-tag.is-primary) {
  background: rgba(37, 99, 235, 0.22);
  border-color: rgba(96, 165, 250, 0.46);
  color: #93c5fd;
}

:global(html.kikoerumanager-dark .circle-bonus-detail-tag.is-success),
:global(body.kikoerumanager-dark .circle-bonus-detail-tag.is-success) {
  background: rgba(5, 150, 105, 0.22);
  border-color: rgba(52, 211, 153, 0.46);
  color: #6ee7b7;
}

:global(html.kikoerumanager-dark .circle-bonus-detail-tag.is-danger),
:global(body.kikoerumanager-dark .circle-bonus-detail-tag.is-danger) {
  background: rgba(220, 38, 38, 0.22);
  border-color: rgba(248, 113, 113, 0.48);
  color: #fca5a5;
}

:global(html.kikoerumanager-dark .circle-bonus-detail-tag.is-disabled),
:global(body.kikoerumanager-dark .circle-bonus-detail-tag.is-disabled) {
  background: rgba(248, 250, 252, 0.12);
  border-color: rgba(226, 232, 240, 0.22);
  color: #cbd5e1;
}

:global(html.kikoerumanager-dark .circle-bonus-detail-linked),
:global(body.kikoerumanager-dark .circle-bonus-detail-linked) {
  color: rgba(203, 213, 225, 0.76);
}

:global(html.kikoerumanager-dark .circle-bonus-detail-title),
:global(body.kikoerumanager-dark .circle-bonus-detail-title) {
  color: rgba(248, 250, 252, 0.94);
}

:global(html.kikoerumanager-dark .circle-bonus-detail-cv),
:global(body.kikoerumanager-dark .circle-bonus-detail-cv) {
  color: #38bdf8;
}

:global(html.kikoerumanager-dark .circle-bonus-detail-action),
:global(body.kikoerumanager-dark .circle-bonus-detail-action) {
  border-color: rgba(226, 232, 240, 0.18);
  background: rgba(255, 255, 255, 0.075);
  color: rgba(244, 244, 245, 0.88);
}

:global(html.kikoerumanager-dark .circle-bonus-detail-action:hover),
:global(body.kikoerumanager-dark .circle-bonus-detail-action:hover) {
  border-color: rgba(226, 232, 240, 0.28);
  background: rgba(255, 255, 255, 0.12);
  color: #ffffff;
}

:global(html.kikoerumanager-dark .circle-bonus-detail-action.import),
:global(body.kikoerumanager-dark .circle-bonus-detail-action.import) {
  border-color: rgba(52, 211, 153, 0.42);
  background: rgba(5, 150, 105, 0.18);
  color: #6ee7b7;
}

@media (max-width: 640px) {
  .circle-bonus-shelf.is-card {
    right: 7px;
    width: min(38%, 76px);
  }

  .circle-bonus-detail-card {
    top: 8px;
    right: 8px;
    left: 8px;
    grid-template-columns: 1fr;
    width: calc(100% - 16px);
  }

  .circle-work-virtual-cell.is-right-half .circle-bonus-detail-card.is-card-inline,
  .circle-work-plain-cell.is-right-half .circle-bonus-detail-card.is-card-inline {
    right: 8px;
    left: 8px;
    transform-origin: top left;
  }

  .circle-bonus-detail-card.is-list-inline {
    width: 100%;
    margin: 0 0 8px 0;
    grid-template-columns: 1fr;
  }

  .circle-bonus-detail-body {
    padding-top: 12px;
  }

  .circle-bonus-detail-actions {
    gap: 5px;
  }
}

.circle-work-viewport :deep(.work-card) {
  height: 100%;
  animation: none;
  will-change: auto;
}

.circle-work-viewport[data-circle-scrolling] .circle-bonus-gift,
.circle-work-viewport[data-circle-scrolling] .circle-bonus-gift::before,
.circle-work-viewport[data-circle-scrolling] .circle-bonus-gift::after {
  animation-play-state: paused;
}

.circle-work-viewport :deep(.work-actions) {
  opacity: 0;
  transform: translateY(3px);
  pointer-events: none;
}

.circle-work-viewport :deep(.work-card:hover .work-actions) {
  opacity: 1;
  transform: translateY(0);
  pointer-events: auto;
}

.circle-work-viewport :deep(.work-list-row) {
  height: 100%;
  box-sizing: border-box;
  animation: none;
}

.circle-work-empty {
  flex: 1;
  min-height: 240px;
  display: flex;
  align-items: center;
  justify-content: center;
  border: 1px dashed var(--circle-border-soft, rgba(203, 213, 225, 0.88));
  border-radius: 16px;
  background: var(--circle-surface-muted, rgba(255, 255, 255, 0.54));
  color: var(--circle-text-muted, #94a3b8);
  font-size: 13px;
  font-weight: 700;
}

.works-pager {
  display: flex;
  justify-content: flex-end;
  flex-shrink: 0;
  margin-top: auto;
  padding-top: 16px;
}

.works-pager :deep(.el-pagination) {
  width: 100%;
  justify-content: flex-end;
}

@keyframes viewportCellEntrance {
  from {
    opacity: 0;
    transform: translateY(10px) scale(0.985);
    filter: saturate(0.92);
  }
  to {
    opacity: 1;
    transform: translateY(0) scale(1);
    filter: saturate(1);
  }
}

@media (prefers-reduced-motion: reduce) {
  .circle-work-virtual-cell.is-motion-active {
    animation: none;
  }
}

@media (max-width: 760px) {
  .works-pager {
    justify-content: center;
  }

  .works-pager :deep(.el-pagination) {
    justify-content: center;
  }
}

@media (max-width: 420px) {
  .circle-work-scroll {
    min-height: 330px;
  }
}

@media (max-width: 640px) {
  .circle-work-viewport :deep(.work-actions) {
    opacity: 1;
    transform: translateY(0);
    pointer-events: auto;
  }

}
</style>
