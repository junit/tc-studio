import assert from 'node:assert/strict'
import test from 'node:test'
import {
  buildBotFilterOptions,
  classifyBotCategory,
  countRunningBots,
  filterAndSortBots,
  partitionBotSections,
} from '../src/components/panels/agent/botListUtils.ts'
import type { ServiceAppearanceMeta } from '../src/lib/defaults.ts'
import type { BotSummary } from '../src/components/panels/agent/drawer/types.ts'
import type { ActiveRunSummary } from '../src/components/panels/agent/types.ts'

const services: ServiceAppearanceMeta[] = [
  {
    id: 'im',
    name: '即时通信 IM',
    shortName: 'IM',
    tag: 'TIM',
    description: 'IM',
    iconName: 'message',
    badgeColor: 'blue',
  },
  {
    id: 'live',
    name: '云直播 (CSS)',
    shortName: '云直播',
    tag: 'CSS',
    description: 'Live',
    iconName: 'video',
    badgeColor: 'emerald',
  },
  {
    id: 'orders',
    name: '订单中心',
    shortName: '订单',
    tag: 'ORD',
    description: 'OpenAPI Orders',
    iconName: 'cloud',
    badgeColor: 'purple',
    protocol: 'openapi',
  },
]

function makeBot(overrides: Partial<BotSummary> & { id: string; name: string }): BotSummary {
  return {
    description: '',
    avatar: '🤖',
    script_skills_count: 0,
    guidelines_count: 0,
    memories_count: 0,
    files_count: 0,
    ...overrides,
  }
}

test('classifyBotCategory reads declared service_scope strictly without keyword guessing', () => {
  assert.equal(
    classifyBotCategory(makeBot({ id: 'core', name: '直播运维助手', is_default: true, service_scope: 'all' }), services).kind,
    'general',
  )
  assert.equal(
    classifyBotCategory(makeBot({ id: 'chat', name: 'IM 群聊日常闲聊', service_scope: 'none' }), services).kind,
    'lightweight',
  )
  assert.equal(
    classifyBotCategory(makeBot({ id: 'all_bot', name: '全能直播间顾问', service_scope: 'all' }), services).kind,
    'general',
  )
  const liveCat = classifyBotCategory(makeBot({ id: 'l1', name: 'Bot', service_scope: 'css' }), services)
  assert.equal(liveCat.key, 'service:live')
  assert.equal(liveCat.label, '云直播')
  assert.equal(liveCat.tag, 'CSS')

  const openapiCat = classifyBotCategory(makeBot({ id: 'o1', name: 'Order Helper', service_scope: 'orders' }), services)
  assert.equal(openapiCat.key, 'service:orders')
  assert.equal(openapiCat.label, '订单')
  assert.equal(openapiCat.tag, 'ORD')
})

test('buildBotFilterOptions keeps static categories separate from running state and avoids hardcoding IM', () => {
  const bots: BotSummary[] = [
    makeBot({ id: 'default_assistant', name: '核心助手', is_default: true, service_scope: 'all' }),
    makeBot({ id: 'order_bot', name: '订单助手', service_scope: 'orders' }),
    makeBot({ id: 'chat_bot', name: '日常助手', service_scope: 'none' }),
  ]
  const activeRuns: Record<string, ActiveRunSummary> = {
    order_bot: {
      run_id: 'r1',
      bot_id: 'order_bot',
      status: 'running',
      stream_status: 'executing',
    },
  }

  assert.equal(countRunningBots(bots, activeRuns), 1)
  const options = buildBotFilterOptions(bots, services)
  assert.deepEqual(
    options.map((o) => [o.key, o.label, o.count]),
    [
      ['all', '全部', 3],
      ['general', '通用', 1],
      ['lightweight', '轻量', 1],
      ['service:orders', '订单', 1],
    ],
  )
})

test('filterAndSortBots prioritizes running bots and default bot and supports multi-term search', () => {
  const bots: BotSummary[] = [
    makeBot({ id: 'b1', name: '订单退款专员', description: '处理退款工单', service_scope: 'orders' }),
    makeBot({ id: 'default_assistant', name: '核心孵化助手', is_default: true, service_scope: 'all' }),
    makeBot({ id: 'b2', name: '直播推流排查', description: '监测推流波动', service_scope: 'live' }),
  ]
  const activeRuns: Record<string, ActiveRunSummary> = {
    b2: { run_id: 'r-live', bot_id: 'b2', status: 'running', stream_status: 'thinking' },
  }

  const sortedAll = filterAndSortBots(bots, activeRuns, services, { filterKey: 'all', searchQuery: '' })
  assert.deepEqual(sortedAll.map((b) => b.id), ['b2', 'default_assistant', 'b1'])

  const onlyRunning = filterAndSortBots(bots, activeRuns, services, { filterKey: 'all', onlyRunning: true, searchQuery: '' })
  assert.deepEqual(onlyRunning.map((b) => b.id), ['b2'])

  const searched = filterAndSortBots(bots, activeRuns, services, { filterKey: 'all', searchQuery: '订单 退款' })
  assert.deepEqual(searched.map((b) => b.id), ['b1'])
})

test('partitionBotSections stays flat for small lists and groups large lists without empty sections', () => {
  const smallBots = [
    makeBot({ id: 'default_assistant', name: 'Core', is_default: true }),
    makeBot({ id: 'b1', name: 'One' }),
  ]
  assert.deepEqual(
    partitionBotSections(smallBots, {}, { groupWhenLarge: true, threshold: 6 }).map((s) => s.title),
    [''],
  )

  const largeBots = [
    makeBot({ id: 'b_run', name: 'RunningBot' }),
    makeBot({ id: 'default_assistant', name: 'Core', is_default: true }),
    makeBot({ id: 'b1', name: 'One' }),
    makeBot({ id: 'b2', name: 'Two' }),
    makeBot({ id: 'b3', name: 'Three' }),
    makeBot({ id: 'b4', name: 'Four' }),
  ]
  const activeRuns: Record<string, ActiveRunSummary> = {
    b_run: { run_id: 'r1', bot_id: 'b_run', status: 'running' },
  }
  const sections = partitionBotSections(largeBots, activeRuns, { groupWhenLarge: true, threshold: 6 })
  assert.deepEqual(
    sections.map((s) => [s.key, s.title, s.bots.map((b) => b.id)]),
    [
      ['running', '运行中', ['b_run']],
      ['builtin', '内置核心', ['default_assistant']],
      ['custom', '自定义智能体', ['b1', 'b2', 'b3', 'b4']],
    ],
  )
})
