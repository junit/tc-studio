import type { ServiceAppearanceMeta } from '../../../lib/defaults.ts'
import type { BotSummary } from './drawer/types.ts'
import type { ActiveRunSummary } from './types.ts'

export type BotCategoryKind = 'general' | 'lightweight' | 'service'
export type BotFilterKind = 'all' | 'running' | BotCategoryKind

export interface BotCategoryInfo {
  key: string
  kind: BotCategoryKind
  serviceId?: string
  label: string
  tag?: string
  badgeColor?: string
}

export interface BotFilterOption {
  key: string
  kind: BotFilterKind
  label: string
  count: number
  badgeColor?: string
}

export interface BotListSection {
  key: string
  title: string
  bots: BotSummary[]
}

const LEGACY_SERVICE_ALIASES: Record<string, string> = {
  tim: 'im',
  css: 'live',
}

function resolveServiceId(rawScope: string, availableServices: ServiceAppearanceMeta[]): string {
  const direct = availableServices.find((svc) => svc.id.toLowerCase() === rawScope)
  if (direct) return direct.id.toLowerCase()
  const alias = LEGACY_SERVICE_ALIASES[rawScope]
  if (alias && availableServices.some((svc) => svc.id.toLowerCase() === alias)) {
    return alias
  }
  return rawScope
}

/**
 * Derive a bot's sidebar category strictly from its declared service_scope/service_type.
 * Never guess domains from free-text names or descriptions.
 */
export function classifyBotCategory(
  bot: BotSummary,
  availableServices: ServiceAppearanceMeta[],
): BotCategoryInfo {
  const rawScope = String(bot.service_scope || (bot as { service_type?: string }).service_type || '')
    .trim()
    .toLowerCase()

  if (rawScope === 'none') {
    return {
      key: 'lightweight',
      kind: 'lightweight',
      label: '轻量',
    }
  }

  if (bot.is_default || !rawScope || rawScope === 'all' || rawScope === 'general') {
    return {
      key: 'general',
      kind: 'general',
      label: '通用',
    }
  }

  const serviceId = resolveServiceId(rawScope, availableServices)
  const matched = availableServices.find((svc) => svc.id.toLowerCase() === serviceId)
  const fallbackTag = serviceId.toUpperCase()
  return {
    key: `service:${serviceId}`,
    kind: 'service',
    serviceId,
    label: matched?.shortName || matched?.tag || fallbackTag,
    tag: matched?.tag || fallbackTag,
    badgeColor: matched?.badgeColor || 'purple',
  }
}

export function buildBotFilterOptions(
  bots: BotSummary[],
  activeRunsMap: Record<string, ActiveRunSummary>,
  availableServices: ServiceAppearanceMeta[],
): BotFilterOption[] {
  const options: BotFilterOption[] = [
    {
      key: 'all',
      kind: 'all',
      label: '全部',
      count: bots.length,
    },
  ]

  let runningCount = 0
  let generalCount = 0
  let lightweightCount = 0
  const serviceBuckets = new Map<string, { label: string; count: number; badgeColor?: string }>()

  for (const bot of bots) {
    if (activeRunsMap[bot.id]?.status === 'running') {
      runningCount += 1
    }
    const category = classifyBotCategory(bot, availableServices)
    if (category.kind === 'general') {
      generalCount += 1
    } else if (category.kind === 'lightweight') {
      lightweightCount += 1
    } else {
      const existing = serviceBuckets.get(category.key)
      if (existing) {
        existing.count += 1
      } else {
        serviceBuckets.set(category.key, {
          label: category.label,
          count: 1,
          badgeColor: category.badgeColor,
        })
      }
    }
  }

  if (runningCount > 0) {
    options.push({
      key: 'running',
      kind: 'running',
      label: '运行中',
      count: runningCount,
    })
  }
  if (generalCount > 0) {
    options.push({
      key: 'general',
      kind: 'general',
      label: '通用',
      count: generalCount,
    })
  }
  if (lightweightCount > 0) {
    options.push({
      key: 'lightweight',
      kind: 'lightweight',
      label: '轻量',
      count: lightweightCount,
    })
  }

  const sortedServices = [...serviceBuckets.entries()].sort(
    (a, b) => b[1].count - a[1].count || a[1].label.localeCompare(b[1].label, 'zh-CN'),
  )
  for (const [key, bucket] of sortedServices) {
    options.push({
      key,
      kind: 'service',
      label: bucket.label,
      count: bucket.count,
      badgeColor: bucket.badgeColor,
    })
  }

  return options
}

export function filterAndSortBots(
  bots: BotSummary[],
  activeRunsMap: Record<string, ActiveRunSummary>,
  availableServices: ServiceAppearanceMeta[],
  options: { filterKey: string; searchQuery: string },
): BotSummary[] {
  const { filterKey, searchQuery } = options
  const terms = searchQuery.trim().toLowerCase().split(/\s+/).filter(Boolean)

  const filtered = bots.filter((bot) => {
    const category = classifyBotCategory(bot, availableServices)
    if (filterKey === 'running') {
      if (activeRunsMap[bot.id]?.status !== 'running') return false
    } else if (filterKey !== 'all') {
      if (category.key !== filterKey) return false
    }

    if (terms.length === 0) return true
    const searchable = [
      bot.name,
      bot.description || '',
      bot.id,
      bot.service_scope || '',
      category.label,
      category.tag || '',
      category.serviceId || '',
    ]
      .join(' ')
      .toLowerCase()

    return terms.every((term) => searchable.includes(term))
  })

  // Keep backend recency order within equal priority tiers: running > built-in default > others.
  const priorityOf = (bot: BotSummary): number => {
    if (activeRunsMap[bot.id]?.status === 'running') return 0
    if (bot.is_default) return 1
    return 2
  }

  return filtered
    .map((bot, index) => ({ bot, index, priority: priorityOf(bot) }))
    .sort((a, b) => a.priority - b.priority || a.index - b.index)
    .map((item) => item.bot)
}

export function partitionBotSections(
  sortedBots: BotSummary[],
  activeRunsMap: Record<string, ActiveRunSummary>,
  options: { groupWhenLarge: boolean; threshold?: number },
): BotListSection[] {
  const threshold = options.threshold ?? 6
  if (!options.groupWhenLarge || sortedBots.length < threshold) {
    return [{ key: 'all', title: '', bots: sortedBots }]
  }

  const running: BotSummary[] = []
  const builtin: BotSummary[] = []
  const custom: BotSummary[] = []

  for (const bot of sortedBots) {
    if (activeRunsMap[bot.id]?.status === 'running') {
      running.push(bot)
    } else if (bot.is_default || bot.is_builtin) {
      builtin.push(bot)
    } else {
      custom.push(bot)
    }
  }

  const sections: BotListSection[] = []
  if (running.length > 0) sections.push({ key: 'running', title: '运行中', bots: running })
  if (builtin.length > 0) sections.push({ key: 'builtin', title: '内置核心', bots: builtin })
  if (custom.length > 0) sections.push({ key: 'custom', title: '自定义智能体', bots: custom })
  return sections.length > 0 ? sections : [{ key: 'all', title: '', bots: sortedBots }]
}
