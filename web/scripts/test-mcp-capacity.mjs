import assert from 'node:assert/strict'
import { test } from 'node:test'
import { compileComponent, mountComponent } from './test-mcp-observation.mjs'

const compiled = await compileComponent('McpCapacityPanel')
const snapshot = (overrides = {}) => ({
  asset_id: 'asset-a', asset_version: 1, state: 'ready', active: 1, waiting: 2, personal_active: 1, personal_waiting: 2, retry_after: 0,
  limits: { max_concurrency: 2, queue_capacity: 8, personal_active: 4, personal_waiting: 8 }, ...overrides,
})
const mount = (t, props = {}) => mountComponent(t, compiled, 'McpCapacityPanel', { assetId: 'asset-a', version: 1, enabled: true, ...props })

test('disabled saved connections do not poll or show stale capacity', t => {
  const panel = mount(t, { enabled: false })
  assert.equal(panel.sent.length, 0)
  assert.match(panel.text(), /连接已停用/)
})

for (const [state, label] of Object.entries({ ready: '可接受请求', open: '连续失败', backoff: '退避等待中', probing: '正在确认服务恢复', recovery_ready: '等待下一次请求', rate_limited: '启动频率上限' })) {
  test(`saved capacity displays ${state} and counts without mutations`, async t => {
    const panel = mount(t)
    panel.sent[0].respond(snapshot({ state, retry_after: 3 })); await panel.flush()
    assert.ok(panel.text().includes(label))
    assert.match(panel.text().replace(/\s+/g, ' '), /此连接排队中的调用 2 \/ 8/)
    assert.match(panel.text().replace(/\s+/g, ' '), /约 3 秒/)
    assert.equal(panel.sent[0].options.cache, 'no-store')
    assert.equal(panel.sent[0].method, 'GET')
    panel.advance(2000)
    assert.equal(panel.sent.length, 2)
    panel.sent[1].respond(snapshot()); await panel.flush()
  })
}

test('target, version and identity changes abort and fence old snapshots', async t => {
  const panel = mount(t)
  const old = panel.sent[0]
  panel.rerender({ assetId: 'asset-b', version: 2 })
  assert.ok(old.options.signal.aborted)
  old.respond(snapshot({ state: 'open' })); await panel.flush()
  assert.ok(!panel.text().includes('连续失败'))
  panel.sent[1].respond(snapshot({ asset_id: 'asset-b', asset_version: 2 })); await panel.flush()
  panel.advance(2000)
  const priorIdentity = panel.sent[2]
  panel.changeIdentity('new-identity', false)
  priorIdentity.respond(snapshot({ asset_id: 'asset-b', asset_version: 2, state: 'open' })); await panel.flush()
  assert.ok(!panel.text().includes('连续失败'))
  panel.rerender()
  panel.sent.at(-1).respond(snapshot({ asset_id: 'asset-b', asset_version: 2 })); await panel.flush()
})

for (const status of [401, 403, 404]) {
  test(`HTTP ${status} clears private counts and stops polling`, async t => {
    const panel = mount(t)
    panel.sent[0].respond({ detail: '<private-upstream-secret>' }, status); await panel.flush()
    assert.equal(panel.timerCount(), 0)
    assert.match(panel.text(), /当前身份无法读取/)
    assert.ok(!panel.text().includes('private-upstream'))
    await panel.click('刷新容量')
    panel.sent[1].respond(snapshot()); await panel.flush()
    assert.match(panel.text(), /此连接执行中的调用/)
  })
}

test('network and version errors hide stale facts and allow explicit recovery', async t => {
  const panel = mount(t)
  panel.sent[0].respond(snapshot()); await panel.flush()
  panel.advance(2000)
  panel.sent[1].reject(); await panel.flush()
  assert.ok(!panel.text().includes('此连接执行中的调用'))
  assert.ok(!panel.text().includes('synthetic private'))
  await panel.click('刷新容量')
  panel.sent[2].respond(snapshot({ asset_version: 2 })); await panel.flush()
  assert.match(panel.text(), /请重新选择该连接/)
  await panel.click('刷新容量')
  panel.sent[3].respond(snapshot()); await panel.flush()
  assert.match(panel.text(), /此连接执行中的调用/)
})

test('unmount aborts active reads and clears request deadlines', async t => {
  const panel = mount(t)
  const pending = panel.sent[0]
  panel.unmount()
  assert.ok(pending.options.signal.aborted)
  pending.respond(snapshot()); await panel.flush()
})

const manager = await compileComponent('ExtensionManagerDialog')
test('budget controls and advanced import use one saved draft without polling overwrites', async t => {
  const asset = { id: 'asset-a', kind: 'mcp', name: 'Synthetic', visibility: 'personal', version: 1, enabled: true,
    config: { transport: 'streamable-http', url: 'https://synthetic.invalid/mcp', auth_type: 'none', mode: 'auto', max_concurrency: 2 }, owned: true, credentials: {} }
  const panel = mountComponent(t, manager, 'ExtensionManagerDialog', { initialTab: 'mcp', botId: 'bot-a', initialConnection: 'asset-a', onClose: () => {} }, [
    ['react-dom', { createPortal: value => value }], ['lucide-react', { X: 'X', Loader2: 'Loader2' }],
    ['./SkillReviewPanel', { SkillReviewPanel: 'SkillReviewPanel', VersionDiffView: 'VersionDiffView' }],
    ['./McpObservationPanel', { McpObservationPanel: 'McpObservationPanel' }],
    ['./McpCapacityPanel', { McpCapacityPanel: 'McpCapacityPanel' }],
    ['./ExtensionMarketPanel', { ExtensionMarketPanel: 'ExtensionMarketPanel' }],
  ])
  async function settleReads() {
    for (let round = 0; round < 5; round++) {
      for (const call of panel.sent.filter(call => !call.settled)) {
        if (call.url.endsWith('/api/extensions')) call.respond({ assets: [asset], secrets_available: true, mcp_access: { allowed: true, reason: '' }, can_manage_templates: false })
        else if (call.url.endsWith('/catalog') || call.url.endsWith('/catalog/refresh')) call.respond({ stale: false, catalog: { tools: [], resources: [], prompts: [] } })
        else if (call.url.endsWith('/bindings')) call.respond({ personal: [], templates: [] })
        else if (call.url.includes('/jobs?active_only=true')) call.respond({ jobs: [], next_cursor: null })
        else if (call.url.endsWith('/storage')) call.respond({ personal: {}, limits: {} })
        else assert.fail(`Unexpected read: ${call.url}`)
      }
      await panel.flush()
    }
  }
  await settleReads()
  const input = label => panel.elements().find(element => element.props['aria-label'] === label)
  assert.equal(input('此连接并发上限').props.value, 2)
  assert.ok(!input('MCP 高级配置 JSON').props.value.includes('max_concurrency'))
  input('MCP 高级配置 JSON').props.onChange({ target: { value: '{"max_concurrency":3,"call_timeout":123}' } }); panel.render()
  assert.equal(input('此连接并发上限').props.value, 3)
  input('此连接并发上限').props.onChange({ target: { value: '4' } }); panel.render()
  assert.ok(!input('MCP 高级配置 JSON').props.value.includes('max_concurrency'))
  assert.ok(!panel.elements().some(element => ['McpCapacityPanel', 'McpObservationPanel'].includes(element.type)), 'Connection editing does not mount diagnostics')
  assert.equal(asset.config.max_concurrency, 2, 'Draft must not mutate saved state')
  await panel.click('连接设置')
  await panel.click('保存并连接')
  const save = panel.sent.find(call => !call.settled && call.method === 'PUT')
  const body = JSON.parse(save.options.body)
  assert.equal(body.config.max_concurrency, 4)
  assert.equal(body.config.call_timeout, 123)
  assert.equal(body.config.queue_capacity, 8)
  Object.assign(asset, { config: body.config, version: 2 })
  save.respond(asset)
  await panel.flush()
  await settleReads()
})
