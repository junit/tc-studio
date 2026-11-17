import assert from 'node:assert/strict'
import { test } from 'node:test'
import { compileComponent, mountComponent } from './test-mcp-observation.mjs'

const compiled = await compileComponent('SkillPackagePanel')
const manager = await compileComponent('ExtensionManagerDialog')
const history = await compileComponent('ExtensionHistoryPanel')
const packages = await compileComponent('McpPackageInstallPanel')
const version = (id = 'version-1', files = { 'SKILL.md': { size: 100 }, 'references/guide.md': { size: 20 }, 'assets/logo.svg': { size: 20 } }) => ({
  id, digest: 'a'.repeat(64), manifest: { description: 'Report instructions', files, source: { license: 'MIT' } },
})
const modules = [
  ['lucide-react', { File: 'File', Folder: 'Folder', Download: 'Download', Loader2: 'Loader2', ChevronDown: 'ChevronDown' }],
  ['@/components/common/MarkdownView', { MarkdownView: 'MarkdownView' }],
  ['./SkillReviewPanel', { SkillReviewPanel: 'SkillReviewPanel', VersionDiffView: 'VersionDiffView' }],
]
const details = (t, props = {}) => mountComponent(t, compiled, 'SkillPackagePanel', {
  assetId: 'skill-1', versions: [version()], enabled: true, busy: false, runtimes: null, onInstall: () => {}, ...props,
}, modules)
const browser = t => mountComponent(t, compiled, 'SkillFileBrowser', { assetId: 'skill-1', version: version() }, modules)
function selectFile(panel, path) {
  panel.elements().find(element => typeof element.type === 'function' && element.type.name === 'FileDirectory').props.onSelect(path)
  panel.render()
}
const preview = (panel, path, text, extra = {}) => panel.sent.findLast(call => !call.settled).respond({
  path, version_id: 'version-1', preview: 'text', text, size: text?.length || 0, ...extra,
})

test('file directory preserves nested paths and search filters without selecting or downloading', async t => {
  const panel = browser(t)
  const tree = panel.moduleExports.fileTree(['references/topic/b.md', 'references/a.md', 'SKILL.md', 'scripts/run.py'])
  assert.equal(tree[0].path, 'SKILL.md', 'The primary instructions must be easy to find')
  assert.equal(tree.find(node => node.name === 'references').children.find(node => node.name === 'topic').children[0].path, 'references/topic/b.md')
  const input = panel.elements().find(element => element.props.id === 'skill-file-search')
  input.props.onChange({ target: { value: 'GUIDE' } }); panel.render()
  const directory = panel.elements().find(element => typeof element.type === 'function' && element.type.name === 'FileDirectory')
  assert.deepEqual(Array.from(directory.props.nodes, node => node.path), ['references'])
  assert.equal(directory.props.nodes[0].children[0].path, 'references/guide.md')
  assert.equal(panel.sent.length, 1, 'Filtering must not fetch or select a different resource')
})

test('mobile file directory starts collapsed and folds after a file selection', async t => {
  const panel = browser(t)
  let toggle = panel.elements().find(element => element.props['aria-controls'] === 'skill-file-directory')
  assert.equal(toggle.props['aria-expanded'], false)
  toggle.props.onClick(); panel.render()
  toggle = panel.elements().find(element => element.props['aria-controls'] === 'skill-file-directory')
  assert.equal(toggle.props['aria-expanded'], true)
  selectFile(panel, 'references/guide.md')
  assert.equal(panel.elements().find(element => element.props['aria-controls'] === 'skill-file-directory').props['aria-expanded'], false)
})

test('file preview ignores late responses and renders Markdown passively while source remains exact', async t => {
  const panel = browser(t)
  const first = panel.sent[0]
  selectFile(panel, 'references/guide.md')
  assert.ok(first.options.signal.aborted)
  preview(panel, 'references/guide.md', '# Guide\n![tracking](https://tracking.invalid/pixel)\n```echarts\n{}\n```')
  await panel.flush()
  first.respond({ path: 'SKILL.md', version_id: 'version-1', preview: 'text', text: 'obsolete', size: 8 }); await panel.flush()
  let markdown = panel.elements().find(element => element.type === 'MarkdownView')
  assert.ok(markdown.props.passive)
  assert.ok(markdown.props.content.startsWith('# Guide'))
  assert.ok(!panel.text().includes('obsolete'))
  await panel.click('源码')
  assert.ok(panel.elements().find(element => element.type === 'CodeEditor').props.value.includes('tracking.invalid/pixel'))
  assert.equal(panel.elements().find(element => element.type === 'CodeEditor').props.readOnly, true)
  assert.ok(!panel.elements().some(element => element.type === 'MarkdownView'))
})

test('binary, large, empty and active-text resources have a safe understandable preview', async t => {
  const panel = browser(t)
  preview(panel, 'SKILL.md', '', { preview: 'too_large', size: 300000 }); await panel.flush()
  assert.ok(panel.text().includes('256 KiB'))
  selectFile(panel, 'assets/logo.svg')
  preview(panel, 'assets/logo.svg', '<svg onload="alert(1)"></svg>'); await panel.flush()
  assert.ok(!panel.elements().some(element => element.type === 'MarkdownView'))
  assert.equal(panel.elements().find(element => element.type === 'CodeEditor').props.value, '<svg onload="alert(1)"></svg>')
  selectFile(panel, 'references/guide.md')
  preview(panel, 'references/guide.md', null, { preview: 'binary', size: 10 }); await panel.flush()
  assert.ok(panel.text().includes('二进制资源'))
  assert.ok(!panel.elements().some(element => element.type === 'iframe' || element.props.dangerouslySetInnerHTML))
})

test('file preview failures release loading and can retry without reloading the whole dialog', async t => {
  const panel = browser(t)
  panel.sent[0].respond({ detail: 'resource unavailable' }, 503); await panel.flush()
  assert.ok(panel.text().includes('resource unavailable'))
  await panel.click('重试读取')
  preview(panel, 'SKILL.md', '---\nname: demo\n---\n# Instructions'); await panel.flush()
  assert.ok(!panel.text().includes('读取文件中'))
  assert.equal(panel.elements().find(element => element.type === 'MarkdownView').props.content, '# Instructions')
})

test('a changed login identity cannot display a previously requested file', async t => {
  const panel = browser(t)
  panel.changeIdentity('another-user')
  preview(panel, 'SKILL.md', 'private previous user content'); await panel.flush()
  assert.ok(!panel.text().includes('private previous user content'))
  assert.ok(!panel.elements().some(element => element.type === 'MarkdownView'))
})

test('instruction-only skills offer file browsing without an empty script selector', async t => {
  const panel = details(t)
  assert.ok(panel.text().includes('没有可单独测试的脚本'))
  assert.ok(!panel.text().includes('脚本测试'))
  assert.ok(panel.elements().some(element => typeof element.type === 'function' && element.type.name === 'SkillFileBrowser'))
  assert.equal(panel.sent.length, 0, 'Reading version metadata must never start a test or an installation')
})

test('version preview preserves the installed pin and only explicit install invokes the callback', async t => {
  const installed = []
  const panel = details(t, { versions: [version('new'), version('old')], installedVersion: 'old', onInstall: id => installed.push(id) })
  const picker = panel.elements().find(element => element.props['aria-label'] === '查看技能版本')
  assert.equal(picker.props.value, 'new')
  assert.ok(!panel.button('切换安装到此版本').props.disabled)
  picker.props.onChange({ target: { value: 'old' } }); panel.render()
  assert.ok(panel.button('此版本已安装').props.disabled)
  assert.deepEqual(installed, [])
  picker.props.onChange({ target: { value: 'new' } }); panel.render()
  await panel.click('切换安装到此版本')
  assert.deepEqual(installed, ['new'])
})

test('script tests receive only executable files and retain the selected immutable version', async t => {
  const item = version('scripts', { 'SKILL.md': {}, 'scripts/README.md': {}, 'scripts/run.py': {}, 'scripts/report.sh': {} })
  const panel = details(t, { versions: [item] })
  await panel.click('脚本测试')
  const review = panel.elements().find(element => element.type === 'SkillReviewPanel')
  assert.deepEqual(Array.from(review.props.scripts), ['scripts/run.py', 'scripts/report.sh'])
  assert.equal(review.props.target.version_id, 'scripts')
})

test('missing optional script runtime is visible before attempting to use the package', async t => {
  const item = version('needs-bash')
  item.manifest.runtime = { external_script_types: ['.sh'] }
  const panel = details(t, { versions: [item], runtimes: { container_enabled: false, profiles: [] } })
  assert.ok(panel.text().includes('本部署尚未提供相应运行环境'))
  assert.ok(panel.text().includes('.sh') && panel.text().includes('可以阅读文件'))
})

test('late version differences cannot replace a different preview, and errors remain retryable', async t => {
  const panel = details(t, { versions: [version('new'), version('old')] })
  await panel.click('版本差异')
  const first = panel.sent[0]
  await panel.click('文件内容')
  assert.ok(first.options.signal.aborted)
  first.respond({ files: [{ path: 'stale' }] }); await panel.flush()
  assert.ok(!panel.elements().some(element => element.type === 'VersionDiffView'))
  await panel.click('版本差异')
  panel.sent[1].respond({ detail: 'try again' }, 503); await panel.flush()
  await panel.click('重试比较')
  panel.sent[2].respond({ files: [{ path: 'current' }] }); await panel.flush()
  assert.equal(panel.elements().find(element => element.type === 'VersionDiffView').props.value.files[0].path, 'current')
})

async function managerPanel(t, { selectedSkill = false, versionFailure = false, jobPage = { jobs: [], next_cursor: null } } = {}) {
  const asset = { id: 'asset-1', kind: 'skill_package', name: 'report', visibility: 'personal', version: 2, enabled: true, owned: true, credentials: {}, config: {}, install: null }
  const panel = mountComponent(t, manager, 'ExtensionManagerDialog', { initialTab: 'mcp', botId: 'public', initialConnection: selectedSkill ? asset.id : undefined, onClose: () => {} }, [
    ['react-dom', { createPortal: value => value }], ['lucide-react', { X: 'X', Loader2: 'Loader2' }],
    ['./McpObservationPanel', { McpObservationPanel: 'McpObservationPanel' }], ['./McpCapacityPanel', { McpCapacityPanel: 'McpCapacityPanel' }], ['./ExtensionMarketPanel', { ExtensionMarketPanel: 'ExtensionMarketPanel' }],
  ])
  async function settle(page = jobPage) {
    for (let round = 0; round < 4; round++) {
      for (const call of panel.sent.filter(call => !call.settled && call.method === 'GET')) {
        if (call.url.endsWith('/api/extensions')) call.respond({ assets: [asset], secrets_available: true, mcp_access: { allowed: true, reason: '' }, can_manage_templates: true })
        else if (call.url.endsWith('/bindings')) call.respond({ personal: [], templates: [] })
        else if (call.url.includes('/jobs?active_only=true')) call.respond(page)
        else if (call.url.endsWith('/storage')) call.respond({ personal: {}, limits: {} })
        else if (call.url.endsWith('/versions')) {
          if (versionFailure) { versionFailure = false; call.respond({ detail: 'temporary version read failure' }, 503) }
          else call.respond({ versions: [version()] })
        }
        else if (call.url.endsWith('/runtimes')) call.respond({ profiles: [], container_enabled: false })
        else assert.fail(`Unexpected GET ${call.url}`)
      }
      await panel.flush()
    }
  }
  await settle()
  return { panel, settle }
}

test('MCP compatibility is understandable and advanced; global reload is absent', async t => {
  const { panel } = await managerPanel(t)
  assert.ok(panel.text().includes('自动适配（推荐）') && panel.text().includes('协议版本号'))
  assert.ok(!panel.text().includes('历史协议') && !panel.text().includes('重新载入'))
  const advanced = panel.elements().find(element => element.type === 'details' && panel.text(element).includes('服务兼容方式'))
  assert.ok(advanced)
  const mode = panel.elements().find(element => element.props['aria-label'] === '服务兼容方式')
  mode.props.onChange({ target: { value: '2026-07-28' } }); panel.render()
  assert.ok(panel.text().includes('不再探测或回退'))
})

test('selecting the current skill does not erase its files or repeat version requests', async t => {
  const { panel } = await managerPanel(t, { selectedSkill: true })
  const count = panel.sent.filter(call => call.url.endsWith('/versions')).length
  const selected = panel.elements().find(element => element.type === 'button' && element.props['aria-current'] === 'true')
  selected.props.onClick(); panel.render(); await panel.flush()
  assert.equal(panel.sent.filter(call => call.url.endsWith('/versions')).length, count)
  assert.equal(panel.elements().find(element => element.type === 'SkillPackagePanel').props.versions.length, 1)
})

test('failed skill details have a contextual retry without resetting the entire workspace', async t => {
  const { panel, settle } = await managerPanel(t, { selectedSkill: true, versionFailure: true })
  assert.ok(panel.text().includes('temporary version read failure'))
  await panel.click('重试读取详情'); await settle()
  assert.ok(!panel.text().includes('temporary version read failure'))
  assert.equal(panel.elements().find(element => element.type === 'SkillPackagePanel').props.assetId, 'asset-1')
})

test('deletion uses the shared confirmation and cancel never sends a request', async t => {
  const { panel } = await managerPanel(t, { selectedSkill: true })
  await panel.click('删除个人扩展')
  let confirm = panel.elements().find(element => element.type === 'ConfirmationDialog')
  assert.ok(confirm.props.description.includes('后台审计会保留'))
  assert.ok(!panel.sent.some(call => call.method === 'DELETE'))
  confirm.props.onCancel(); panel.render()
  assert.ok(!panel.elements().some(element => element.type === 'ConfirmationDialog'))
  await panel.click('删除个人扩展')
  confirm = panel.elements().find(element => element.type === 'ConfirmationDialog')
  confirm.props.onConfirm(); panel.render()
  assert.equal(panel.sent.filter(call => call.method === 'DELETE').length, 1)
  panel.sent.find(call => call.method === 'DELETE').respond({ detail: 'version conflict' }, 409); await panel.flush()
  assert.ok(panel.text().includes('version conflict'))
})

test('unfinished imports offer recovery in the skills page without a second history page', async t => {
  const { panel, settle } = await managerPanel(t, { jobPage: { jobs: [{ id: 'job-1', state: 'running', operation: 'import', asset_id: 'asset-1', asset_name: 'Interrupted import', created_at: 100, updated_at: 105, can_resume: true, can_cancel: true }], next_cursor: null } })
  await panel.click('技能包'); await settle()
  assert.ok(panel.text().includes('待处理导入') && panel.text().includes('Interrupted import'))
  assert.ok(!panel.text().includes('导入任务') && !panel.text().includes('已删除'))
  await panel.click('恢复导入')
  const resume = panel.sent.find(call => call.method === 'POST')
  assert.equal(resume.url, '/api/extensions/jobs/job-1/resume')
  resume.respond({ state: 'succeeded' }); await panel.flush()
  await settle({ jobs: [], next_cursor: null })
  assert.ok(!panel.text().includes('Interrupted import'))
  assert.ok(panel.text().includes('导入已恢复'))
})

test('pending import polling follows skill selections and stops after completion', async t => {
  const pending = { jobs: [{ id: 'pending-1', state: 'running', operation: 'import', asset_id: 'asset-1', asset_name: 'In progress', created_at: 100, updated_at: 101, can_resume: false, can_cancel: true }], next_cursor: null }
  const { panel, settle } = await managerPanel(t, { selectedSkill: true, jobPage: pending })
  panel.elements().find(element => element.type === 'button' && panel.text(element).replace(/\s/g, '') === '新建技能包').props.onClick(); panel.render(); await settle()
  const before = panel.sent.filter(call => call.url.includes('/jobs?active_only=true')).length
  panel.advance(2500); await panel.flush(); await settle({ jobs: [], next_cursor: null })
  assert.ok(panel.sent.filter(call => call.url.includes('/jobs?active_only=true')).length > before)
  assert.ok(!panel.text().includes('In progress'))
  assert.equal(panel.timerCount(), 0, 'Completed tasks must not retain a polling loop')
})

test('administrator launch templates explain where they are used and do not invoke a container', async t => {
  const { panel } = await managerPanel(t)
  await panel.click('本机运行环境')
  assert.ok(panel.text().includes('连接远程 HTTP / SSE 服务时不需要模板'))
  assert.ok(panel.elements().some(element => element.props['aria-label'] === '启动模板镜像'))
  assert.ok(panel.elements().some(element => element.props['aria-label'] === '启动模板命令'))
  assert.ok(!panel.sent.some(call => call.method !== 'GET'))
  const secrets = panel.elements().find(element => element.props['aria-label'] === '启动模板密钥名称')
  secrets.props.onChange({ target: { value: 'ACCESS_TOKEN,' } }); panel.render()
  assert.equal(panel.elements().find(element => element.props['aria-label'] === '启动模板密钥名称').props.value, 'ACCESS_TOKEN, ')
  panel.elements().find(element => element.props['aria-label'] === '启动模板密钥名称').props.onChange({ target: { value: 'ACCESS_TOKEN, API_KEY' } }); panel.render()
  assert.equal(panel.elements().find(element => element.props['aria-label'] === '启动模板密钥名称').props.value, 'ACCESS_TOKEN, API_KEY')
})

test('daily navigation has only installed and discovery views; advanced tools stay in More', async t => {
  const { panel, settle } = await managerPanel(t)
  assert.deepEqual(panel.elements().filter(element => element.props.role === 'tab').map(element => panel.text(element)), ['技能包', 'MCP'])
  const navigation = () => panel.elements().find(element => element.props['aria-label'] === 'MCP 功能' || element.props['aria-label'] === '技能功能')
  assert.deepEqual(panel.elements(navigation()).filter(element => element.type === 'button').map(element => panel.text(element)), ['我的连接', '发现 MCP'])
  await panel.click('技能包')
  assert.deepEqual(panel.elements(navigation()).filter(element => element.type === 'button').map(element => panel.text(element)), ['我的技能包', '发现技能包'])
  assert.ok(!panel.text().includes('导入任务'))
  assert.equal(panel.elements().filter(element => element.type === 'button' && panel.text(element) === '保存技能包').length, 1)
  assert.ok(panel.elements(panel.elements().find(element => element.type === 'footer')).some(element => element.type === 'button' && panel.text(element) === '保存技能包'))
  await panel.click('发现技能包')
  assert.equal(panel.elements().find(element => element.type === 'ExtensionMarketPanel').props.provider, 'skill-packages')
  await panel.click('容量与配额'); await settle()
  assert.ok(panel.elements().some(element => typeof element.type === 'function' && element.type.name === 'StorageUsage'))
  await panel.click('诊断记录')
  assert.ok(panel.elements().some(element => element.type === 'ExtensionHistoryPanel'))
  await panel.click('仓库与私有来源')
  assert.ok(panel.text().includes('普通安装无需配置'))
  await panel.click('MCP'); await panel.click('发现 MCP')
  assert.equal(panel.elements().find(element => element.type === 'ExtensionMarketPanel').props.provider, 'mcp')
  assert.ok(!panel.sent.some(call => call.method !== 'GET'))
})

test('switching top-level tabs and utility pages protects an unsaved skill draft', async t => {
  const { panel } = await managerPanel(t)
  await panel.click('技能包')
  panel.elements().find(element => element.type === 'MarkdownEditor').props.onChange('unsaved skill instructions'); panel.render()
  for (const label of ['MCP', '容量与配额', '诊断记录']) {
    await panel.click(label)
    const confirmation = panel.elements().find(element => element.type === 'ConfirmationDialog')
    assert.ok(confirmation)
    confirmation.props.onCancel(); panel.render()
    assert.equal(panel.elements().find(element => element.type === 'MarkdownEditor').props.value, 'unsaved skill instructions')
  }
})

test('closing or switching types protects an unsubmitted package form without enabling remote connection save', async t => {
  const { panel } = await managerPanel(t)
  const child = mountComponent(t, packages, 'McpPackageInstallPanel', panel.elements().find(element => element.type === 'McpPackageInstallPanel').props)
  child.sent[0].respond({ enabled: true, items: [] }); await child.flush()
  child.elements().find(element => element.props['aria-label'] === 'MCP 包名').props.onChange({ target: { value: '@example/pending' } }); await child.flush(); await panel.flush()
  assert.ok(panel.button('保存并连接').props.disabled, 'The connection footer must not submit a package draft as an empty remote connection')
  for (const label of ['关闭', '技能包']) {
    await panel.click(label)
    const confirmation = panel.elements().find(element => element.type === 'ConfirmationDialog')
    assert.ok(confirmation, 'Leaving an unsubmitted package must require an explicit discard')
    confirmation.props.onCancel(); panel.render()
    assert.equal(child.elements().find(element => element.props['aria-label'] === 'MCP 包名').props.value, '@example/pending')
  }
  panel.elements().find(element => element.props.placeholder === 'https://service.example/mcp').props.onChange({ target: { value: 'https://example.org/remote' } }); panel.render()
  await panel.click('保存并连接')
  const saveConfirmation = panel.elements().find(element => element.type === 'ConfirmationDialog')
  assert.ok(saveConfirmation.props.description.includes('包表单中的信息尚未提交'))
  assert.equal(panel.sent.filter(call => call.method !== 'GET').length, 0)
  saveConfirmation.props.onCancel(); panel.render()
  assert.equal(child.elements().find(element => element.props['aria-label'] === 'MCP 包名').props.value, '@example/pending')
})

const historyPage = (records = [], next_cursor = null) => ({ records, next_cursor, retention: { audit_days: 90, jobs_days: 30, personal_audits: 1000 } })
const historyItem = (id, extra = {}) => ({ id, asset_id: 'asset-1', asset_name: 'Synthetic MCP', kind: 'mcp', asset_status: 'available', action: 'mcp-activity', state: 'failed', source: 'job', created_at: 100, ...extra })

test('operation history renders MCP and skill outcomes as text and paginates without duplicates', async t => {
  const selected = []
  const panel = mountComponent(t, history, 'ExtensionHistoryPanel', { onSelect: id => selected.push(id) })
  assert.equal(panel.sent[0].options.cache, 'no-store')
  panel.sent[0].respond(historyPage([historyItem('j:1', { asset_name: '<img src=x>', state: 'interrupted' })], 'next+cursor')); await panel.flush()
  assert.ok(panel.text().includes('已中断') && panel.text().includes('<img src=x>'))
  assert.ok(!panel.elements().some(element => element.type === 'img' || element.props.dangerouslySetInnerHTML))
  await panel.click('查看扩展'); assert.deepEqual(selected, ['asset-1'])
  await panel.click('查看更早操作')
  assert.ok(panel.sent.at(-1).url.includes('cursor=next%2Bcursor'))
  panel.sent.at(-1).respond(historyPage([historyItem('j:1'), historyItem('a:2', { action: 'version.install', kind: 'skill_package', state: 'recorded', source: 'audit', asset_status: 'deleted' })])); await panel.flush()
  assert.equal(panel.elements().filter(element => element.type === 'li').length, 2)
  assert.ok(panel.text().includes('安装技能版本'))
  const record = panel.elements().filter(element => element.type === 'li')[1]
  const summary = record.props.children.filter(element => element.type !== 'details').map(element => panel.text(element)).join('')
  assert.ok(!summary.includes('已删除') && !summary.includes('已记录'), 'Current deletion must not change the apparent outcome of every past operation')
  assert.ok(panel.text(record).includes('该扩展目前已删除'), 'Current availability belongs in optional diagnostic details')
})

test('history filters fence stale responses and identity changes cannot expose old records', async t => {
  const panel = mountComponent(t, history, 'ExtensionHistoryPanel', { onSelect: () => {} })
  const first = panel.sent[0]
  panel.elements().find(element => element.props['aria-label'] === '操作记录类型').props.onChange({ target: { value: 'mcp' } }); panel.render()
  assert.ok(first.options.signal.aborted)
  assert.ok(panel.sent.at(-1).url.endsWith('family=mcp'))
  first.respond(historyPage([historyItem('stale', { asset_name: 'private stale name' })])); await panel.flush()
  assert.ok(!panel.text().includes('private stale name'))
  panel.changeIdentity('other-login')
  panel.sent.at(-1).respond(historyPage([historyItem('another', { asset_name: 'private other name' })])); await panel.flush()
  assert.ok(!panel.text().includes('private other name'))
  panel.unmount()
  assert.equal(panel.timerCount(), 0)
})

test('history failures can retry locally and unmount cancels pending work', async t => {
  const panel = mountComponent(t, history, 'ExtensionHistoryPanel', { onSelect: () => {} })
  panel.sent[0].respond({ detail: 'synthetic storage unavailable' }, 503); await panel.flush()
  assert.ok(panel.text().includes('synthetic storage unavailable'))
  await panel.click('重试读取记录')
  panel.sent[1].respond(historyPage()); await panel.flush()
  assert.ok(panel.text().includes('暂无操作记录') && !panel.text().includes('synthetic storage unavailable'))
  await panel.click('刷新记录')
  const pending = panel.sent.at(-1)
  panel.unmount(); assert.ok(pending.options.signal.aborted)
  pending.respond(historyPage([historyItem('late')])); await panel.flush()
})
