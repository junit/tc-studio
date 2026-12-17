import test from 'node:test'
import assert from 'node:assert/strict'
import { compileComponent, mountComponent } from './test-mcp-observation.mjs'

const manager = await compileComponent('ExtensionManagerDialog')
const consent = await compileComponent('ConsentGateCard')

async function mount(t, { admin = true, selectedKind = 'source', authentication = 'ed25519', personal = false, authType = 'none', configured = false, existingSources = [], sourceName = 'Packages' } = {}) {
  const skill = { id: 'skill-a', kind: 'skill_package', name: 'synthetic', visibility: 'personal', version: 4, owned: true, enabled: true, config: {}, credentials: {} }
  let source = { id: 'source-a', kind: 'source', name: sourceName, version: 2, visibility: personal ? 'personal' : 'shared', owned: personal, enabled: true, credentials: configured ? { 'source.token': { configured: true } } : {},
    config: { provider: 'github', repository: 'synthetic/skills', commit: 'a'.repeat(40), subdirectory: 'synthetic', license: 'MIT', auth_type: authType } }
  const panel = mountComponent(t, manager, 'ExtensionManagerDialog', { initialTab: 'mcp', botId: 'public-bot', initialConnection: selectedKind === 'source' ? source.id : skill.id, onClose: () => {} }, [
    ['react-dom', { createPortal: value => value }], ['lucide-react', { X: 'X', Loader2: 'Loader2' }],
    ['./SkillReviewPanel', { SkillReviewPanel: 'SkillReviewPanel', VersionDiffView: 'VersionDiffView' }],
    ['./McpObservationPanel', { McpObservationPanel: 'McpObservationPanel' }], ['./McpCapacityPanel', { McpCapacityPanel: 'McpCapacityPanel' }],
    ['./ExtensionMarketPanel', { ExtensionMarketPanel: 'ExtensionMarketPanel' }],
  ])
  async function settle() {
    for (let round = 0; round < 5; round++) {
      for (const call of panel.sent.filter(call => !call.settled && call.method === 'GET')) {
        if (call.url.endsWith('/api/extensions')) call.respond({ assets: [source, skill, ...existingSources], can_manage_templates: admin, secrets_available: true, mcp_access: { allowed: true, reason: '' } })
        else if (call.url.endsWith('/bindings')) call.respond({ personal: [], templates: [] })
        else if (call.url.endsWith('/storage')) call.respond({ personal: {}, limits: {} })
        else if (call.url.includes('/jobs?active_only=true')) call.respond({ jobs: [], next_cursor: null })
        else if (call.url.endsWith('/versions')) call.respond({ versions: [{ id: 'v1', digest: 'a'.repeat(64), manifest: { description: 'Synthetic', source: { authentication }, files: { 'SKILL.md': {}, 'scripts/report.sh': {} }, runtime: { external_script_types: ['.sh'], unsupported_script_types: ['.sh'] } } }] })
        else if (call.url.endsWith('/runtimes')) call.respond({ python: 'controlled', container_enabled: true, profiles: [{ id: 'bash', label: 'Bash', suffixes: ['.sh'], timeout: 20 }] })
        else assert.fail('Unexpected GET ' + call.url)
      }
      await panel.flush()
    }
  }
  await settle()
  return { panel, settle, field: label => panel.elements().find(element => element.props['aria-label'] === label),
    change(label, value) { const field = this.field(label); assert.ok(field, label); field.props.onChange({ target: { value } }); panel.render() },
    save: value => { source = value }, source: () => source, skill }
}

test('source editor has explicit GitLab/archive/signature fields and one versioned save', async t => {
  const ctx = await mount(t)
  ctx.change('技能来源类型', 'gitlab')
  assert.equal(ctx.field('GitLab 服务地址').props.value, 'https://gitlab.com')
  ctx.change('仓库路径', 'group/team/repo')
  ctx.change('固定 commit（40 位）', 'b'.repeat(40))
  ctx.change('技能目录', 'synthetic')
  await ctx.panel.click('保存技能来源')
  const call = ctx.panel.sent.find(value => !value.settled && value.method === 'PUT')
  const payload = JSON.parse(call.options.body)
  assert.equal(payload.expected_version, 2)
  assert.equal(payload.config.provider, 'gitlab')
  assert.equal(payload.config.repository, 'group/team/repo')
  ctx.save({ ...ctx.source(), version: 3, config: payload.config }); call.respond(ctx.source()); await ctx.panel.flush(); await ctx.settle()
  ctx.change('技能来源类型', 'archive')
  assert.ok(!ctx.field('仓库路径'))
  assert.ok(ctx.field('固定版本 ZIP 地址') && ctx.field('ZIP SHA-256'))
  ctx.change('Ed25519 公钥（Base64）', 'synthetic-key')
  ctx.change('ZIP 签名（Base64）', 'synthetic-signature')
  ctx.change('Ed25519 公钥（Base64）', '')
  assert.equal(ctx.field('Ed25519 公钥（Base64）').props.value, '')
})

test('source import sends current source and chosen skill versions and preserves explicit install', async t => {
  const ctx = await mount(t)
  ctx.change('来源导入目标', 'skill-a')
  await ctx.panel.click('获取并检查已保存版本')
  const call = ctx.panel.sent.find(value => !value.settled && value.method === 'POST')
  const url = new URL(call.url, 'https://synthetic.invalid')
  assert.equal(url.searchParams.get('expected_source_version'), '2')
  assert.equal(url.searchParams.get('asset_id'), 'skill-a')
  assert.equal(url.searchParams.get('expected_version'), '4')
  call.respond({ asset: ctx.skill }); await ctx.panel.flush(); await ctx.settle()
  assert.ok(ctx.panel.text().includes('查看差异后选择安装'))
  assert.ok(!ctx.panel.sent.some(value => value.url.endsWith('/install')))
})

test('unsaved source draft blocks import and failed import releases busy state', async t => {
  const ctx = await mount(t)
  ctx.change('固定 commit（40 位）', 'b'.repeat(40))
  let button = ctx.panel.elements().find(element => element.type === 'button' && element.props.children === '获取并检查已保存版本')
  assert.ok(button.props.disabled)
  ctx.change('固定 commit（40 位）', 'a'.repeat(40))
  await ctx.panel.click('获取并检查已保存版本')
  const call = ctx.panel.sent.find(value => !value.settled && value.method === 'POST')
  call.respond({ detail: '来源版本已变更' }, 409); await ctx.panel.flush()
  assert.ok(ctx.panel.text().includes('来源版本已变更'))
  button = ctx.panel.elements().find(element => element.type === 'button' && element.props.children === '获取并检查已保存版本')
  assert.ok(!button.props.disabled)
})

test('non-admin source is read only and runtime status separates signature from content review', async t => {
  const source = await mount(t, { admin: false })
  assert.ok(!source.field('技能来源类型'))
  assert.ok(source.field('来源导入目标'))
  const skill = await mount(t, { selectedKind: 'skill_package' })
  const details = skill.panel.elements().find(element => element.type === 'SkillPackagePanel')
  assert.equal(details.props.versions[0].manifest.source.authentication, 'ed25519')
  assert.deepEqual(Array.from(details.props.versions[0].manifest.runtime.external_script_types), ['.sh'])
  assert.equal(details.props.runtimes.profiles[0].id, 'bash')
})

test('container script consent uses its own action and does not claim cloud destructive access', async t => {
  const decisions = []
  const panel = mountComponent(t, consent, 'ConsentGateCard', { approval: { approval_id: 'appr-a', kind: 'extension_script', api_path: 'skill:a/scripts/report.sh', target_summary: 'Synthetic · Bash', warning: '运行此固定版本脚本', payload: { version_id: 'v1', script: 'scripts/report.sh', arguments: { value: 7 } } }, onDecide: value => decisions.push(value) }, [
    ['lucide-react', Object.fromEntries(['ShieldAlert', 'CheckCircle2', 'XCircle', 'Clock', 'ChevronDown', 'ChevronUp', 'Copy', 'Check', 'AlertTriangle', 'Loader2'].map(key => [key, key]))],
    ['@/components/ui/badge', { Badge: 'Badge' }],
    ['@/lib/clipboard', { copyText: async () => true }],
  ])
  assert.ok(panel.text().includes('确认运行技能脚本') && panel.text().includes('report.sh'))
  assert.ok(!panel.text().includes('腾讯云') && !panel.text().includes('不可逆破坏'))
  await panel.click('确认本次执行')
  assert.deepEqual(decisions, ['approve'])
})

test('skill version review receives container scripts and current deployment runtime facts', async t => {
  const ctx = await mount(t, { selectedKind: 'skill_package' })
  const details = ctx.panel.elements().find(element => element.type === 'SkillPackagePanel')
  assert.ok(details)
  assert.ok(Object.keys(details.props.versions[0].manifest.files).includes('scripts/report.sh'))
  assert.equal(details.props.runtimes.profiles[0].id, 'bash')
  assert.equal(details.props.versions[0].id, 'v1')
})

test('private shared sources clone with current version and never accept shared credentials', async t => {
  const ctx = await mount(t, { admin: false, authType: 'token' })
  assert.ok(ctx.panel.button('获取并检查已保存版本').props.disabled)
  assert.ok(!ctx.field('个人来源访问令牌'))
  await ctx.panel.click('创建个人来源')
  const call = ctx.panel.sent.find(value => !value.settled && value.method === 'POST')
  assert.equal(call.url, '/api/extensions/sources/source-a/clone')
  assert.equal(JSON.parse(call.options.body).expected_version, 2)
  call.respond({ ...ctx.source(), id: 'personal-a', visibility: 'personal', owned: true })
  ctx.save({ ...ctx.source(), id: 'personal-a', visibility: 'personal', owned: true }); await ctx.panel.flush(); await ctx.settle()
  assert.ok(ctx.field('个人来源访问令牌'))
})

test('personal private source saves token separately from definition and reloads new version', async t => {
  const ctx = await mount(t, { admin: false, authType: 'token', personal: true })
  assert.ok(!ctx.field('技能来源类型'))
  ctx.change('个人来源访问令牌', 'synthetic-token')
  const entered = ctx.field('个人来源访问令牌').props.value
  assert.ok(ctx.panel.button('获取并检查已保存版本').props.disabled)
  await ctx.panel.click('保存来源令牌')
  const call = ctx.panel.sent.find(value => !value.settled && value.method === 'PUT')
  assert.equal(call.url, '/api/extensions/sources/source-a/credentials')
  assert.deepEqual(JSON.parse(call.options.body), { values: { 'source.token': entered }, expected_version: 2 })
  ctx.save({ ...ctx.source(), version: 3, credentials: { 'source.token': { configured: true } } })
  call.respond(ctx.source()); await ctx.panel.flush(); await ctx.settle()
  assert.equal(ctx.field('个人来源访问令牌').props.value, '')
  assert.ok(!ctx.panel.button('获取并检查已保存版本').props.disabled)
  assert.ok(!ctx.panel.sent.some(value => value.url.endsWith('/sources/source-a')))
})

test('personal private source clear uses null and failed save recovers controls', async t => {
  const ctx = await mount(t, { admin: false, authType: 'token', personal: true, configured: true })
  await ctx.panel.click('清除来源令牌')
  const call = ctx.panel.sent.find(value => !value.settled && value.method === 'PUT')
  assert.equal(JSON.parse(call.options.body).values['source.token'], null)
  call.respond({ detail: 'synthetic conflict' }, 409); await ctx.panel.flush()
  assert.ok(ctx.panel.text().includes('synthetic conflict'))
  assert.ok(!ctx.panel.button('清除来源令牌').props.disabled)
})

test('market completion refreshes actual assets without leaving discovery or creating another connection', async t => {
  const ctx = await mount(t, { admin: false })
  await ctx.panel.click('MCP'); await ctx.panel.click('发现 MCP')
  const market = ctx.panel.elements().find(element => element.type === 'ExtensionMarketPanel')
  assert.ok(market)
  const updating = market.props.onChanged()
  await ctx.settle(); await updating; ctx.panel.render()
  assert.equal(ctx.panel.elements().find(element => element.type === 'ExtensionMarketPanel').props.provider, 'mcp')
  assert.ok(!ctx.field('连接方式'))
  assert.ok(!ctx.panel.sent.some(value => value.method !== 'GET'))
})

test('out-of-order parallel completion refreshes cannot replace the newest asset list', async t => {
  const ctx = await mount(t, { admin: false, selectedKind: 'skill_package' })
  await ctx.panel.click('发现技能包')
  const market = ctx.panel.elements().find(element => element.type === 'ExtensionMarketPanel')
  const first = market.props.onChanged(); const oldRequest = ctx.panel.sent.at(-1)
  const second = market.props.onChanged(); const newRequest = ctx.panel.sent.at(-1)
  newRequest.respond({ assets: [ctx.skill, { ...ctx.skill, id: 'skill-b', name: 'Newest installation' }], can_manage_templates: false, secrets_available: true, mcp_access: { allowed: true, reason: '' } })
  await ctx.panel.flush()
  oldRequest.respond({ assets: [ctx.skill], can_manage_templates: false, secrets_available: true, mcp_access: { allowed: true, reason: '' } })
  await ctx.settle(); await Promise.all([first, second]); ctx.panel.render()
  await ctx.panel.click('我的技能包')
  assert.ok(ctx.panel.text().includes('Newest installation'))
})

test('administrator package preparation preserves exact identity and never creates an HTTP draft', async t => {
  const ctx = await mount(t)
  await ctx.panel.click('MCP'); await ctx.panel.click('发现 MCP')
  const market = ctx.panel.elements().find(element => element.type === 'ExtensionMarketPanel')
  const reference = { server_name: 'org.example/server', registry_type: 'npm', identifier: '@org/server', version: '1.2.3', metadata_digest: 'a'.repeat(64) }
  market.props.onPrepareStdio('Weather', reference); ctx.panel.render()
  assert.ok(ctx.field('目录包关联') && !ctx.field('连接方式'))
  assert.deepEqual(JSON.parse(ctx.field('模板配置 JSON').props.value).market_package, reference)
  assert.ok(ctx.panel.text().includes('无需再选择模板或输入命令'))
  assert.ok(!ctx.panel.sent.some(value => value.method !== 'GET'))
})

test('creating another personal source preserves old credentials and chooses a unique Unicode-safe name', async t => {
  const name = '😀'.repeat(100)
  const existing = { id: 'old-personal', kind: 'source', name: name + '（我的来源）', visibility: 'personal', owned: true, enabled: true, config: {}, credentials: { 'source.token': { configured: true } } }
  const ctx = await mount(t, { admin: false, sourceName: name, existingSources: [existing] })
  await ctx.panel.click('创建个人来源')
  const call = ctx.panel.sent.find(value => !value.settled && value.method === 'POST')
  assert.equal(JSON.parse(call.options.body).name, name + '（我的来源） 2')
  assert.ok(!ctx.panel.sent.some(value => value.method === 'DELETE' || value.url.includes('/credentials')))
  call.respond({ detail: 'synthetic response' }, 409); await ctx.panel.flush()
})
