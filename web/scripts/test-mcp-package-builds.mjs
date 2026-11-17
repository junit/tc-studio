import assert from 'node:assert/strict'
import { test } from 'node:test'
import { compileComponent, mountComponent } from './test-mcp-observation.mjs'

const compiled = await compileComponent('McpPackageInstallPanel')
const item = (state = 'queued') => ({ id: 'install-a', name: 'Example MCP', state, asset_id: null, error: null })
function mountStatus(t, value = item()) {
  const updates = [], installed = [], managed = []
  const panel = mountComponent(t, compiled, 'McpBuildStatus', { item: value, onUpdate: next => updates.push(next), onInstalled: async () => installed.push(true), onManage: id => managed.push(id) })
  return { panel, updates, installed, managed }
}

test('durable build progress polls without running tools and stops after personal connection is installed', async t => {
  const { panel, updates, installed } = mountStatus(t)
  assert.equal(panel.sent.length, 0)
  panel.advance(500); await panel.flush()
  assert.equal(panel.sent[0].url, '/api/extensions/mcp/installations/install-a')
  panel.sent[0].respond(item('resolving')); await panel.flush()
  assert.equal(updates[0].state, 'resolving')
  panel.rerender({ item: updates[0] })
  assert.ok(panel.text().includes('解析并下载依赖'))
  panel.advance(500); await panel.flush()
  panel.sent.at(-1).respond({ ...item('installed'), asset_id: 'connection' }); await panel.flush()
  panel.rerender({ item: updates.at(-1) })
  assert.equal(installed.length, 1)
  assert.equal(panel.timerCount(), 0)
  assert.equal(panel.sent.filter(call => call.method !== 'GET').length, 0)
})

for (const kind of ['template_repair', 'artifact_repair']) test(`${kind} has its own completion state and never offers a new connection`, async t => {
  const { panel, updates, installed } = mountStatus(t, { ...item('succeeded'), kind })
  assert.ok(panel.text().includes('发布恢复的运行环境'))
  assert.ok(panel.button('取消恢复'))
  panel.advance(500); await panel.flush()
  panel.sent[0].respond({ ...item('repaired'), kind }); await panel.flush()
  panel.rerender({ item: updates.at(-1) })
  assert.ok(panel.text().includes('运行环境已恢复'))
  assert.ok(!panel.text().includes('状态暂不可用') && !panel.text().includes('配置使用'))
  assert.equal(installed.length, 1)
  assert.equal(panel.timerCount(), 0)
  assert.equal(panel.sent.filter(call => call.method !== 'GET').length, 0)
})

test('cancel affects own durable intent and retry retains the same installation identity', async t => {
  const { panel, updates } = mountStatus(t)
  await panel.click('取消添加')
  assert.equal(panel.sent[0].url, '/api/extensions/mcp/installations/install-a/cancel')
  panel.sent[0].respond(item('cancelled')); await panel.flush()
  panel.rerender({ item: updates.at(-1) })
  assert.equal(panel.timerCount(), 0)
  await panel.click('重试')
  assert.equal(panel.sent.at(-1).url, '/api/extensions/mcp/installations/install-a/retry')
  panel.sent.at(-1).respond(item('queued')); await panel.flush()
  assert.equal(updates.at(-1).id, 'install-a')
})

test('closed page only stops polling and late completion cannot update an unmounted view', async t => {
  const { panel, updates, installed } = mountStatus(t)
  panel.advance(500); await panel.flush()
  const pending = panel.sent[0]
  panel.unmount()
  assert.ok(pending.options.signal.aborted)
  pending.respond({ ...item('installed'), asset_id: 'connection' }); await panel.flush()
  assert.equal(updates.length, 0); assert.equal(installed.length, 0)
  assert.equal(panel.sent.filter(call => call.method === 'POST').length, 0)
})

test('identity changes fence late installation state and stop further polling', async t => {
  const { panel, updates } = mountStatus(t)
  panel.advance(500); await panel.flush()
  panel.changeIdentity('different-user')
  panel.sent[0].respond(item('failed')); await panel.flush()
  panel.advance(5000); await panel.flush()
  assert.equal(updates.length, 0); assert.equal(panel.sent.length, 1)
})

test('failed status reads recover with polling instead of leaving an infinite disabled state', async t => {
  const { panel } = mountStatus(t)
  panel.advance(500); await panel.flush()
  panel.sent[0].respond({ detail: 'Temporarily unavailable' }, 503); await panel.flush()
  assert.ok(panel.text().includes('Temporarily unavailable'))
  panel.advance(2000); await panel.flush()
  assert.equal(panel.sent.length, 2)
  panel.sent[1].respond(item('preparing')); await panel.flush()
})

test('package form sends structured selections and names only, supports refresh restoration', async t => {
  const panel = mountComponent(t, compiled, 'McpPackageInstallPanel', { refreshKey: 0, onChanged: async () => {}, onManage: () => {} })
  panel.sent[0].respond({ enabled: true, items: [item()] }); await panel.flush()
  assert.ok(panel.elements().some(element => element.type?.name === 'McpBuildStatus' && element.props.item.id === 'install-a'))
  const field = label => panel.elements().find(element => element.props['aria-label'] === label)
  field('MCP 包名').props.onChange({ target: { value: '@example/mcp' } }); panel.render()
  field('MCP 包版本').props.onChange({ target: { value: '^1.2.0' } }); panel.render()
  await panel.click('添加')
  const request = panel.sent.at(-1), payload = JSON.parse(request.options.body)
  assert.equal(request.url, '/api/extensions/mcp/installations')
  assert.equal(payload.package.identifier, '@example/mcp'); assert.equal(payload.package.version, '^1.2.0')
  assert.deepEqual(payload.package.arguments, []); assert.deepEqual(payload.package.secret_env_names, [])
  assert.ok(!('command' in payload.package) && !('env' in payload.package))
  request.respond({ installation: { ...item(), id: 'new' } }, 202); await panel.flush()
  assert.equal(panel.elements().filter(element => element.type?.name === 'McpBuildStatus').length, 2)
})

test('completed packages retain their configuration action when the list refreshes', async t => {
  const managed = []
  const panel = mountComponent(t, compiled, 'McpPackageInstallPanel', { refreshKey: 0, onChanged: async () => {}, onManage: id => managed.push(id) })
  panel.sent[0].respond({ enabled: true, items: [{ ...item('installed'), asset_id: 'completed-connection' }] }); await panel.flush()
  const status = panel.elements().find(element => element.type?.name === 'McpBuildStatus')
  assert.ok(status)
  assert.equal(status.props.item.state, 'installed')
  status.props.onManage(status.props.item.asset_id)
  assert.deepEqual(managed, ['completed-connection'])
})

test('malformed input errors reset the package add button without submitting arbitrary code', async t => {
  const panel = mountComponent(t, compiled, 'McpPackageInstallPanel', { refreshKey: 0, onChanged: async () => {}, onManage: () => {} })
  panel.sent[0].respond({ enabled: true, items: [] }); await panel.flush()
  panel.elements().find(element => element.props['aria-label'] === 'MCP 包名').props.onChange({ target: { value: 'example' } }); panel.render()
  const args = panel.elements().find(element => element.type === 'label' && panel.text(element).includes('启动参数（JSON 数组）')).props.children.find(element => element?.type === 'input')
  args.props.onChange({ target: { value: '{bad}' } }); panel.render()
  await panel.click('添加')
  assert.equal(panel.sent.length, 1)
  assert.equal(panel.button('添加').props.disabled, false)
  assert.ok(panel.text().includes('启动参数必须是有效的 JSON 字符串数组'))
})

test('a status response started before cancel cannot undo cancellation or announce installation', async t => {
  const { panel, updates, installed } = mountStatus(t)
  panel.advance(500); await panel.flush()
  const oldRead = panel.sent[0]
  await panel.click('取消添加')
  panel.sent[1].respond(item('cancelled'))
  oldRead.respond({ ...item('installed'), asset_id: 'obsolete-connection' })
  await panel.flush()
  assert.deepEqual(updates.map(value => value.state), ['cancelled'])
  assert.equal(installed.length, 0)
})

test('installation list timeout is distinct from disabled deployment and can retry locally', async t => {
  const panel = mountComponent(t, compiled, 'McpPackageInstallPanel', { refreshKey: 0, onChanged: async () => {}, onManage: () => {} })
  assert.ok(!panel.text().includes('管理员尚未启用自动容器构建'))
  panel.advance(15000); await panel.flush()
  assert.ok(panel.sent[0].options.signal.aborted)
  assert.ok(panel.text().includes('读取安装任务超时'))
  await panel.click('重试读取安装任务')
  panel.sent.at(-1).respond({ enabled: true, items: [item()] }); await panel.flush()
  assert.ok(!panel.text().includes('读取安装任务超时'))
  assert.ok(panel.elements().some(element => element.type?.name === 'McpBuildStatus'))
  panel.sent[0].respond({ enabled: false, items: [] }); await panel.flush()
  assert.ok(!panel.text().includes('管理员尚未启用自动容器构建'), 'A timed-out read cannot replace a successful retry')
})

test('only a successful package submission clears the unsaved draft marker', async t => {
  const dirty = []
  const panel = mountComponent(t, compiled, 'McpPackageInstallPanel', { refreshKey: 0, onChanged: async () => {}, onManage: () => {}, onDraftChange: value => dirty.push(value) })
  panel.sent[0].respond({ enabled: true, items: [] }); await panel.flush()
  panel.elements().find(element => element.props['aria-label'] === 'MCP 包名').props.onChange({ target: { value: '@example/pending' } }); panel.render()
  assert.equal(dirty.at(-1), true)
  await panel.click('添加')
  panel.sent.at(-1).respond({ detail: 'Retry package submission' }, 503); await panel.flush()
  assert.equal(dirty.at(-1), true)
  await panel.click('添加')
  panel.sent.at(-1).respond({ installation: item() }, 202); await panel.flush()
  assert.equal(dirty.at(-1), false)
})

test('a list snapshot started before submission cannot remove the newly queued package', async t => {
  const panel = mountComponent(t, compiled, 'McpPackageInstallPanel', { refreshKey: 0, onChanged: async () => {}, onManage: () => {} })
  panel.sent[0].respond({ enabled: true, items: [] }); await panel.flush()
  panel.rerender({ refreshKey: 1 })
  const oldList = panel.sent.at(-1)
  panel.elements().find(element => element.props['aria-label'] === 'MCP 包名').props.onChange({ target: { value: '@example/new' } }); panel.render()
  await panel.click('添加')
  panel.sent.at(-1).respond({ installation: item() }, 202); await panel.flush()
  oldList.respond({ enabled: true, items: [] }); await panel.flush()
  assert.ok(panel.elements().some(element => element.type?.name === 'McpBuildStatus' && element.props.item.id === 'install-a'))
})

test('many completed package builds collapse into a disclosure while active builds stay expanded', async t => {
  const panel = mountComponent(t, compiled, 'McpPackageInstallPanel', { refreshKey: 0, onChanged: async () => {}, onManage: () => {} })
  panel.sent[0].respond({ enabled: true, items: [
    item('preparing'),
    { ...item('installed'), id: 'done-1', name: 'pkg-1', asset_id: 'a1' },
    { ...item('installed'), id: 'done-2', name: 'pkg-2', asset_id: 'a2' },
    { ...item('repaired'), id: 'done-3', name: 'pkg-3', asset_id: 'a3' },
  ] }); await panel.flush()
  const completedGroup = panel.elements().find(element => element.type === 'details' && panel.text(element).includes('已完成准备的包环境（3）'))
  assert.ok(completedGroup)
  assert.equal(completedGroup.props.open, false)
  assert.equal(panel.elements().filter(element => element.type?.name === 'McpBuildStatus').length, 4)
})
