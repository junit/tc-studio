import test from 'node:test'
import assert from 'node:assert/strict'
import { compileComponent, mountComponent } from './test-mcp-observation.mjs'

const compiled = await compileComponent('ExtensionMarketPanel')
const skill = { name: 'synthetic <img src=x>', repository: 'org/repo', skill: 'pdf', installs: 25 }
const remote = { id: 'a'.repeat(64), transport: 'streamable-http', label: '远程 HTTP', available: true, config: { url: 'https://example.org/mcp' } }
const mcp = { name: 'org.example/weather', title: 'Weather', version: '1.0.0', description: '<script>text</script>', status: 'active', options: [remote] }
function mount(t, provider = 'skill-packages') {
  const managed = [], prepared = [], changed = []
  const panel = mountComponent(t, compiled, 'ExtensionMarketPanel', { provider, onPrepareStdio: (...args) => prepared.push(args), onManage: async id => { managed.push(id) }, onChanged: async () => { changed.push(true) } })
  const field = label => panel.elements().find(element => element.props['aria-label'] === label)
  const change = (label, value) => { field(label).props.onChange({ target: { value } }); panel.render() }
  return { panel, managed, prepared, changed, field, change }
}
async function search(t) {
  const ctx = mount(t)
  ctx.change('扩展搜索词', 'pdf')
  await ctx.panel.click('搜索')
  ctx.panel.sent.at(-1).respond({ items: [skill], next_cursor: null, skipped: 1 }); await ctx.panel.flush()
  return ctx
}

test('search is explicit, sends only query to provider and renders hostile metadata as text', async t => {
  const ctx = mount(t)
  assert.equal(ctx.panel.sent.length, 0)
  ctx.change('扩展搜索词', 'pdf & #')
  await ctx.panel.click('搜索')
  const request = ctx.panel.sent[0]
  assert.equal(request.url, '/api/extensions/market/skill-packages?q=pdf%20%26%20%23')
  assert.equal(request.options.cache, 'no-store')
  request.respond({ items: [skill], next_cursor: null, skipped: 1 }); await ctx.panel.flush()
  assert.ok(ctx.panel.text().includes('<img src=x>'))
  assert.ok(!ctx.panel.elements().some(element => element.type === 'img' || element.props.dangerouslySetInnerHTML))
  assert.equal(ctx.panel.sent.length, 1)
})

const review = (name = 'pdf') => ({ name, markdown: `---\nname: ${name}\n---\n# Read before installing`, source: { repository: 'org/repo', commit: 'a'.repeat(40), subdirectory: `skills/${name}` }, instructions_digest: 'b'.repeat(64), bundle_digest: 'c'.repeat(64), files: ['SKILL.md', 'scripts/run.py'], runtime: { python: true } })

test('preview shows fixed content and requires confirmation before immutable import and install', async t => {
  const ctx = await search(t)
  await ctx.panel.click(`预览 ${skill.name}`)
  const request = ctx.panel.sent.at(-1)
  assert.equal(request.url, '/api/extensions/market/skill-packages/resolve')
  request.respond(review()); await ctx.panel.flush()
  assert.equal(ctx.changed.length, 0)
  assert.equal(ctx.panel.sent.length, 2)
  assert.ok(ctx.panel.text().includes('固定提交') && ctx.panel.text().includes('scripts/run.py'))
  assert.equal(ctx.panel.elements().find(element => element.type === 'MarkdownView').props.passive, true)
  await ctx.panel.click('确认导入并安装')
  const imported = ctx.panel.sent.at(-1)
  assert.equal(imported.url, '/api/extensions/market/skill-packages/import')
  assert.deepEqual(JSON.parse(imported.options.body), { source: review().source, instructions_digest: 'b'.repeat(64), bundle_digest: 'c'.repeat(64), install: true })
  imported.respond({ asset: { id: 'skill-a' }, state: 'installed' }); await ctx.panel.flush()
  assert.ok(ctx.panel.text().includes('已安装'))
  assert.equal(ctx.changed.length, 1)
  await ctx.panel.click('管理'); assert.deepEqual(ctx.managed, ['skill-a'])
})

test('different packages preview concurrently and keep their own fixed versions', async t => {
  const ctx = mount(t)
  const second = { ...skill, name: 'Spreadsheet', skill: 'xlsx' }
  ctx.change('扩展搜索词', 'files'); await ctx.panel.click('搜索')
  ctx.panel.sent.at(-1).respond({ items: [skill, second], skipped: 0 }); await ctx.panel.flush()
  await ctx.panel.click(`预览 ${skill.name}`); const first = ctx.panel.sent.at(-1)
  await ctx.panel.click(`预览 ${second.name}`); const other = ctx.panel.sent.at(-1)
  other.respond(review('xlsx')); await ctx.panel.flush()
  assert.ok(ctx.panel.button(`预览 ${skill.name}`).props.disabled)
  first.respond(review('pdf')); await ctx.panel.flush()
  assert.equal(ctx.panel.elements().filter(element => element.props['aria-label'] === '市场技能包审阅').length, 2)
  assert.equal(ctx.changed.length, 0)
})

test('different MCP services can be added concurrently and retain both results', async t => {
  const ctx = mount(t, 'mcp')
  const second = { ...mcp, name: 'org.example/files', title: 'Files', options: [{ ...remote, id: 'c'.repeat(64) }] }
  ctx.change('扩展搜索词', 'example'); await ctx.panel.click('搜索')
  ctx.panel.sent.at(-1).respond({ items: [mcp, second], skipped: 0 }); await ctx.panel.flush()
  await ctx.panel.click('添加 Weather')
  const firstRequest = ctx.panel.sent.at(-1)
  assert.ok(!ctx.panel.button('添加 Files').props.disabled, 'Another MCP service must stay addable')
  await ctx.panel.click('添加 Files')
  const secondRequest = ctx.panel.sent.at(-1)
  firstRequest.respond({ asset: { id: 'mcp-a', enabled: true } }); await ctx.panel.flush()
  secondRequest.respond({ asset: { id: 'mcp-b', enabled: true } }); await ctx.panel.flush()
  assert.equal(ctx.panel.elements().filter(element => element.type === 'button' && ctx.panel.text(element) === '配置使用').length, 2)
  assert.equal(ctx.changed.length, 2)
})

test('parallel failures stay on their own rows and retrying one does not erase another failure', async t => {
  const ctx = mount(t)
  const second = { ...skill, name: 'Spreadsheet', skill: 'xlsx' }
  ctx.change('扩展搜索词', 'files'); await ctx.panel.click('搜索')
  ctx.panel.sent.at(-1).respond({ items: [skill, second], skipped: 0 }); await ctx.panel.flush()
  await ctx.panel.click(`预览 ${skill.name}`); const firstRequest = ctx.panel.sent.at(-1)
  await ctx.panel.click(`预览 ${second.name}`); const secondRequest = ctx.panel.sent.at(-1)
  firstRequest.respond({ detail: 'PDF invalid' }, 422); await ctx.panel.flush()
  secondRequest.respond({ detail: 'XLSX invalid' }, 422); await ctx.panel.flush()
  const row = name => ctx.panel.elements().find(element => element.props['data-market-result'] === `org/repo/${name}`)
  assert.ok(ctx.panel.text(row('pdf')).includes('PDF invalid') && !ctx.panel.text(row('pdf')).includes('XLSX invalid'))
  assert.ok(ctx.panel.text(row('xlsx')).includes('XLSX invalid'))
  await ctx.panel.click(`预览 ${skill.name}`)
  assert.ok(ctx.panel.text(row('xlsx')).includes('XLSX invalid'))
  ctx.panel.sent.at(-1).respond(review()); await ctx.panel.flush()
  assert.ok(!ctx.panel.text(row('pdf')).includes('PDF invalid'))
})

test('stop waiting cancels every parallel request and a retry is fenced from all older completions', async t => {
  const ctx = mount(t)
  const second = { ...skill, name: 'Spreadsheet', skill: 'xlsx' }
  ctx.change('扩展搜索词', 'files'); await ctx.panel.click('搜索')
  ctx.panel.sent.at(-1).respond({ items: [skill, second], skipped: 0 }); await ctx.panel.flush()
  await ctx.panel.click(`预览 ${skill.name}`); const firstRequest = ctx.panel.sent.at(-1)
  await ctx.panel.click(`预览 ${second.name}`); const secondRequest = ctx.panel.sent.at(-1)
  assert.equal(ctx.panel.timerCount(), 2)
  await ctx.panel.click('停止等待')
  assert.ok(firstRequest.options.signal.aborted && secondRequest.options.signal.aborted)
  assert.equal(ctx.panel.timerCount(), 0)
  await ctx.panel.click(`预览 ${skill.name}`); const retry = ctx.panel.sent.at(-1)
  firstRequest.respond({ asset: { id: 'old-a' } }); secondRequest.respond({ asset: { id: 'old-b' } }); await ctx.panel.flush()
  assert.ok(!ctx.panel.text().includes('已安装') && ctx.panel.button(`预览 ${skill.name}`).props.disabled)
  assert.equal(ctx.panel.timerCount(), 1)
  retry.respond(review()); await ctx.panel.flush()
  assert.equal(ctx.changed.length, 0)
})

test('one request timing out does not abort or release a later parallel request', async t => {
  const ctx = mount(t)
  const second = { ...skill, name: 'Spreadsheet', skill: 'xlsx' }
  ctx.change('扩展搜索词', 'files'); await ctx.panel.click('搜索')
  ctx.panel.sent.at(-1).respond({ items: [skill, second], skipped: 0 }); await ctx.panel.flush()
  await ctx.panel.click(`预览 ${skill.name}`); const firstRequest = ctx.panel.sent.at(-1)
  ctx.panel.advance(1000)
  await ctx.panel.click(`预览 ${second.name}`); const secondRequest = ctx.panel.sent.at(-1)
  ctx.panel.advance(159000)
  assert.ok(firstRequest.options.signal.aborted && !secondRequest.options.signal.aborted)
  firstRequest.reject(); await ctx.panel.flush()
  assert.ok(!ctx.panel.button(`预览 ${skill.name}`).props.disabled && ctx.panel.button(`预览 ${second.name}`).props.disabled)
  secondRequest.respond(review('xlsx')); await ctx.panel.flush()
  assert.ok(ctx.panel.text().includes('等待超时') && ctx.panel.text().includes('固定提交'))
})

test('failed installation leaves the row retryable, repeat click sends one request only', async t => {
  const ctx = await search(t)
  const action = ctx.panel.button(`预览 ${skill.name}`)
  action.props.onClick(); action.props.onClick(); ctx.panel.render()
  assert.equal(ctx.panel.sent.length, 2)
  ctx.panel.sent.at(-1).respond({ detail: 'Package could not be verified' }, 422); await ctx.panel.flush()
  assert.ok(ctx.panel.text().includes('Package could not be verified'))
  assert.ok(!ctx.panel.button(`预览 ${skill.name}`).props.disabled)
  await ctx.panel.click(`预览 ${skill.name}`)
  ctx.panel.sent.at(-1).respond(review()); await ctx.panel.flush()
  assert.ok(ctx.panel.text().includes('固定提交') && !ctx.panel.text().includes('Package could not be verified'))
})

test('stop waiting aborts and fences late install results; search can reconcile server completion', async t => {
  const ctx = await search(t)
  await ctx.panel.click(`预览 ${skill.name}`)
  const late = ctx.panel.sent.at(-1)
  await ctx.panel.click('停止等待')
  assert.ok(late.options.signal.aborted)
  late.respond(review()); await ctx.panel.flush()
  assert.ok(!ctx.panel.text().includes('已安装') && !ctx.changed.length)
  await ctx.panel.click('搜索')
  ctx.panel.sent.at(-1).respond({ items: [{ ...skill, installation: { asset_id: 'skill-a', state: 'installed' } }], skipped: 0 }); await ctx.panel.flush()
  assert.ok(ctx.panel.text().includes('已安装'))
  assert.ok(!ctx.panel.elements().some(element => element.props['aria-label'] === `预览 ${skill.name}`))
})

test('switching directory aborts old request and fences late results without locking controls', async t => {
  const ctx = mount(t)
  ctx.change('扩展搜索词', 'pdf')
  await ctx.panel.click('搜索')
  const old = ctx.panel.sent[0]
  ctx.panel.rerender({ provider: 'mcp' })
  assert.ok(old.options.signal.aborted && !ctx.panel.button('搜索').props.disabled)
  old.respond({ items: [skill], next_cursor: null, skipped: 0 }); await ctx.panel.flush()
  assert.ok(!ctx.panel.text().includes('org/repo'))
  ctx.change('扩展搜索词', 'pdf')
  await ctx.panel.click('搜索')
  assert.equal(ctx.panel.sent.at(-1).url, '/api/extensions/market/mcp?q=pdf')
  ctx.panel.sent.at(-1).respond({ items: [], next_cursor: null, skipped: 0 }); await ctx.panel.flush()
})

test('HTTP failures and network errors reset busy and allow an explicit retry', async t => {
  const ctx = mount(t)
  ctx.change('扩展搜索词', 'pdf')
  await ctx.panel.click('搜索')
  ctx.panel.sent.at(-1).respond({ detail: { message: 'synthetic throttle' } }, 429); await ctx.panel.flush()
  assert.ok(ctx.panel.text().includes('synthetic throttle') && !ctx.panel.button('搜索').props.disabled)
  await ctx.panel.click('搜索')
  ctx.panel.sent.at(-1).reject(); await ctx.panel.flush()
  assert.ok(!ctx.panel.button('搜索').props.disabled)
  assert.equal(ctx.panel.sent.length, 2)
})

test('network policy failures identify deployment settings and no directory picker is needed', async t => {
  const ctx = mount(t)
  assert.ok(!ctx.field('市场目录'))
  ctx.change('扩展搜索词', 'pdf'); await ctx.panel.click('搜索')
  ctx.panel.sent.at(-1).respond({ detail: { code: 'market_network_policy', message: '目录访问被网络策略阻止：https://skills.sh', origin: 'https://skills.sh' } }, 502); await ctx.panel.flush()
  assert.ok(ctx.panel.text().includes('TC_STUDIO_EXTENSION_PRIVATE_ORIGINS'))
  assert.ok(ctx.panel.text().includes('配置 → 网络访问 → 部署级私网例外') && ctx.panel.text().includes('network.toml'))
  assert.ok(ctx.panel.text().includes('TC_STUDIO_EXTENSION_PROXY_URL') && ctx.panel.text().includes('--force-recreate'))
  assert.ok(!ctx.panel.button('搜索').props.disabled)
  await ctx.panel.click('清空搜索')
  assert.ok(!ctx.panel.text().includes('TC_STUDIO_EXTENSION_PRIVATE_ORIGINS'))
})

test('website rule denial points to scoped rules and clears when the query changes', async t => {
  const ctx = mount(t)
  ctx.change('扩展搜索词', 'pdf'); await ctx.panel.click('搜索')
  ctx.panel.sent.at(-1).respond({ detail: { code: 'market_website_policy', message: '当前扩展网站规则不允许访问 https://skills.sh' } }, 502); await ctx.panel.flush()
  assert.ok(ctx.panel.text().includes('技能来源与 MCP HTTP'))
  assert.ok(!ctx.panel.text().includes('TC_STUDIO_EXTENSION_PRIVATE_ORIGINS'))
  ctx.change('扩展搜索词', 'github')
  assert.ok(!ctx.panel.text().includes('私网例外不能覆盖拒绝域名'))
})

test('a failed repeat search cannot leave an old success result next to the failure', async t => {
  const ctx = await search(t)
  assert.ok(ctx.panel.text().includes('org/repo'))
  await ctx.panel.click('搜索')
  ctx.panel.sent.at(-1).respond({ detail: { code: 'market_dns', message: '目录域名 DNS 解析失败' } }, 502); await ctx.panel.flush()
  assert.ok(ctx.panel.text().includes('DNS 解析失败'))
  assert.ok(!ctx.panel.text().includes('org/repo') && !ctx.panel.text().includes('已显示 1 个结果'))
})

test('MCP adds directly using server-verified identity, keeps row and supports settings', async t => {
  const ctx = mount(t, 'mcp')
  ctx.change('扩展搜索词', 'weather')
  await ctx.panel.click('搜索')
  ctx.panel.sent.at(-1).respond({ items: [mcp], next_cursor: 'opaque:/?x=1&y=2', skipped: 0 }); await ctx.panel.flush()
  await ctx.panel.click('添加 Weather')
  const added = ctx.panel.sent.at(-1)
  assert.equal(added.url, '/api/extensions/market/mcp/add')
  assert.deepEqual(JSON.parse(added.options.body), { name: mcp.name, version: mcp.version, option_id: remote.id })
  assert.ok(!ctx.panel.text().includes('草稿'))
  added.respond({ asset: { id: 'mcp-a', enabled: true } }); await ctx.panel.flush()
  assert.ok(ctx.panel.text().includes('已添加'))
  assert.equal(ctx.changed.length, 1)
  await ctx.panel.click('配置使用'); assert.deepEqual(ctx.managed, ['mcp-a'])
  await ctx.panel.click('加载更多结果')
  assert.equal(ctx.panel.sent.at(-1).url, '/api/extensions/market/mcp?q=weather&cursor=opaque%3A%2F%3Fx%3D1%26y%3D2')
  ctx.panel.sent.at(-1).respond({ items: [mcp], next_cursor: null, skipped: 0 }); await ctx.panel.flush()
  assert.equal(ctx.panel.elements().filter(element => element.props['data-market-result']).length, 1)
})

test('stdio packages use their approved environment directly, no HTTP fallback or command draft', async t => {
  const ctx = mount(t, 'mcp')
  ctx.change('扩展搜索词', 'weather'); await ctx.panel.click('搜索')
  const option = { id: 'b'.repeat(64), label: 'pypi（stdio）', transport: 'stdio', available: true,
    package: { registry_type: 'pypi', identifier: 'weather-mcp', version: '2.0.0' },
    config: { transport: 'stdio', stdio_template_id: 'approved-a', stdio_template_version: 2 } }
  ctx.panel.sent.at(-1).respond({ items: [{ ...mcp, options: [option] }], skipped: 0 }); await ctx.panel.flush()
  assert.ok(ctx.panel.text().includes('pypi（stdio）') && ctx.panel.text().includes('weather-mcp'))
  await ctx.panel.click('添加 Weather')
  assert.equal(JSON.parse(ctx.panel.sent.at(-1).options.body).option_id, option.id)
  ctx.panel.sent.at(-1).respond({ asset: { id: 'local-a', enabled: true } }); await ctx.panel.flush()
  assert.ok(ctx.panel.text().includes('已添加') && !ctx.panel.text().includes('HTTP'))
  await ctx.panel.click('搜索')
  ctx.panel.sent.at(-1).respond({ items: [{ ...mcp, options: [{ ...option, asset_id: 'local-a', asset_stale: true, asset_enabled: true }] }], skipped: 0 }); await ctx.panel.flush()
  assert.ok(ctx.panel.text().includes('需更新'))
  await ctx.panel.click('更新')
  assert.equal(JSON.parse(ctx.panel.sent.at(-1).options.body).option_id, option.id)
  ctx.panel.sent.at(-1).respond({ asset: { id: 'local-a', enabled: true } }); await ctx.panel.flush()
  assert.ok(ctx.panel.text().includes('已添加') && !ctx.panel.text().includes('需更新'))
})

test('unprepared stdio clearly blocks add; administrator gets a package-specific setup entry', async t => {
  const ctx = mount(t, 'mcp')
  ctx.change('扩展搜索词', 'weather'); await ctx.panel.click('搜索')
  const option = { id: 'b'.repeat(64), label: 'npm（stdio）', transport: 'stdio', available: false,
    reason: '此包尚未准备本机运行环境', package: { identifier: '@org/weather', version: '1.0.0' } }
  ctx.panel.sent.at(-1).respond({ items: [{ ...mcp, options: [option] }], skipped: 0 }); await ctx.panel.flush()
  assert.ok(ctx.panel.button('暂不可添加').props.disabled)
  assert.ok(ctx.panel.text().includes(option.reason) && !ctx.panel.text().includes('远程 HTTP'))
  assert.equal(ctx.panel.sent.length, 1)
  await ctx.panel.click('搜索')
  ctx.panel.sent.at(-1).respond({ items: [{ ...mcp, options: [{ ...option, can_prepare: true }] }], skipped: 0 }); await ctx.panel.flush()
  await ctx.panel.click('准备运行环境')
  assert.deepEqual(ctx.prepared, [['Weather', option.package]])
  assert.equal(ctx.panel.sent.length, 2)
})

test('identity change and unmount fence all stale results and clean request timers', async t => {
  const ctx = mount(t)
  ctx.change('扩展搜索词', 'pdf'); await ctx.panel.click('搜索')
  ctx.panel.changeIdentity('other-user')
  ctx.panel.sent[0].respond({ items: [skill], next_cursor: null, skipped: 0 }); await ctx.panel.flush()
  assert.ok(!ctx.panel.text().includes('org/repo'))
  const second = mount(t)
  second.change('扩展搜索词', 'pdf'); await second.panel.click('搜索')
  const request = second.panel.sent.at(-1)
  second.panel.unmount()
  assert.ok(request.options.signal.aborted)
  request.respond({ items: [skill], next_cursor: null, skipped: 0 }); await second.panel.flush()
})

test('server installation state is authoritative and never inferred from display names', async t => {
  const ctx = mount(t)
  ctx.change('扩展搜索词', 'pdf'); await ctx.panel.click('搜索')
  ctx.panel.sent.at(-1).respond({ items: [
    { ...skill, installation: { asset_id: 'skill-a', state: 'installed' } },
    { ...skill, repository: 'other/repo', installation: null },
    { ...skill, repository: 'third/repo', installation: { asset_id: 'disabled-a', state: 'disabled' } },
  ], skipped: 0 }); await ctx.panel.flush()
  assert.ok(ctx.panel.text().includes('已安装') && ctx.panel.text().includes('已停用'))
  const buttons = ctx.panel.elements().filter(element => element.props['aria-label'] === `预览 ${skill.name}`)
  assert.equal(buttons.length, 1)
  buttons[0].props.onClick(); ctx.panel.render()
  assert.equal(JSON.parse(ctx.panel.sent.at(-1).options.body).repository, 'other/repo')
  ctx.panel.sent.at(-1).respond({ detail: '同名技能' }, 409); await ctx.panel.flush()
  assert.ok(ctx.panel.text().includes('同名技能'))
})

test('Chinese IME confirmation does not submit an incomplete search', async t => {
  const ctx = mount(t)
  ctx.change('扩展搜索词', '文件')
  const input = ctx.panel.elements().find(element => element.props['aria-label'] === '扩展搜索词')
  input.props.onKeyDown({ key: 'Enter', nativeEvent: { isComposing: true }, preventDefault() { assert.fail('IME Enter must remain available to the editor') } })
  await ctx.panel.flush()
  assert.equal(ctx.panel.sent.length, 0)
  input.props.onKeyDown({ key: 'Enter', nativeEvent: { isComposing: false }, preventDefault() {} })
  await ctx.panel.flush()
  assert.equal(ctx.panel.sent.at(-1).url, '/api/extensions/market/skill-packages?q=%E6%96%87%E4%BB%B6')
  ctx.panel.sent.at(-1).respond({ items: [], next_cursor: null, skipped: 0 }); await ctx.panel.flush()
})

test('clearing search aborts pending work and fences late results', async t => {
  const ctx = mount(t)
  ctx.change('扩展搜索词', 'pdf'); await ctx.panel.click('搜索')
  const request = ctx.panel.sent.at(-1)
  await ctx.panel.click('清空搜索')
  assert.equal(ctx.panel.elements().find(element => element.props['aria-label'] === '扩展搜索词').props.value, '')
  assert.ok(request.options.signal.aborted)
  request.respond({ items: [skill], next_cursor: null, skipped: 0 }); await ctx.panel.flush()
  assert.ok(!ctx.panel.text().includes('org/repo'))
})

test('standard package add returns durable preparation status while other add buttons stay usable', async t => {
  const { panel, change, changed } = mount(t, 'mcp')
  const option = { id: 'b'.repeat(64), transport: 'stdio', label: 'npm（stdio）', available: true, automatic_build: true, package: { identifier: '@example/server', version: '^1' } }
  change('扩展搜索词', 'weather'); await panel.click('搜索')
  panel.sent.at(-1).respond({ items: [{ ...mcp, options: [option] }, { ...mcp, name: 'other/weather', title: 'Other', options: [remote] }], skipped: 0, next_cursor: null }); await panel.flush()
  await panel.click('添加 Weather')
  panel.sent.at(-1).respond({ installation: { id: 'durable', name: 'Weather', state: 'queued', asset_id: null, error: null } }, 202); await panel.flush()
  const status = panel.elements().find(element => element.type === 'McpBuildStatus').props
  assert.equal(status.item.id, 'durable')
  assert.equal(panel.button('添加 Other').props.disabled, false)
  assert.equal(changed.length, 0)
  status.onUpdate({ ...status.item, state: 'installed', asset_id: 'built-connection' }); await status.onInstalled(); panel.render()
  assert.ok(panel.text().includes('已添加')); assert.equal(changed.length, 1)
  assert.ok(panel.button('配置使用'))
})
