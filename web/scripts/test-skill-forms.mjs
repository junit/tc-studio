/** Actual component state tests; browser coverage lives in verify_skill_forms_ui.py. */
import assert from 'node:assert/strict'
import { test } from 'node:test'
import { compileComponent, mountComponent } from './test-mcp-observation.mjs'

const editor = await compileComponent('ScriptSkillEditor')
const review = await compileComponent('SkillReviewPanel')
const manager = await compileComponent('ExtensionManagerDialog')
const portal = ['react-dom', { createPortal: value => value }]
const skill = { name: 'report', code: 'def execute():\n    return 1\n', description: 'Report', revision: 4, input_schema: {}, schema_format: 'description-map' }
const by = (panel, predicate) => {
  const found = panel.elements().filter(predicate)
  assert.equal(found.length, 1)
  return found[0]
}
const code = (panel, label) => by(panel, element => element.type === 'CodeEditor' && element.props.label === label)
const change = (panel, element, value) => { element.props.onChange(value); panel.render() }
const payload = call => JSON.parse(call.options.body)

test('script creation uses CodeEditor and revision zero; repeat events send once', async t => {
  let saved = 0
  const panel = mountComponent(t, editor, 'ScriptSkillEditor', { botId: 'agent', onSaved: () => saved++, onClose: () => {} }, [portal])
  const input = panel.elements().find(element => element.type === 'input' && !element.props.value)
  input.props.onChange({ target: { value: 'report' } }); panel.render()
  change(panel, code(panel, 'Python 脚本'), skill.code)
  const action = panel.button('保存脚本技能').props.onClick
  action(); action(); await panel.flush()
  assert.equal(panel.sent.length, 1)
  assert.equal(panel.sent[0].url, '/api/agent/bots/agent/script-skills')
  assert.deepEqual(payload(panel.sent[0]), { name: 'report', description: '', python_code: skill.code, schema_format: 'description-map', input_schema: {}, expected_revision: 0 })
  panel.sent[0].respond({ skill: { ...skill, revision: 1 } }); await panel.flush()
  assert.equal(saved, 1)
})

test('script editing loads current revision and conflict retains code and schema draft', async t => {
  const panel = mountComponent(t, editor, 'ScriptSkillEditor', { botId: 'agent', skill, onSaved: () => assert.fail('conflict cannot save'), onClose: () => {} }, [portal])
  assert.ok(panel.button('保存脚本技能').props.disabled)
  panel.sent[0].respond({ skill: { ...skill, revision: 5 } }); await panel.flush()
  change(panel, code(panel, 'Python 脚本'), 'def execute(value):\n    return value + 1\n')
  change(panel, code(panel, '入参契约 JSON'), '{"type":"object","required":["value"]}')
  by(panel, e => e.type === 'select').props.onChange({ target: { value: 'json-schema-2020-12' } }); panel.render()
  await panel.click('保存脚本技能')
  const call = panel.sent.at(-1)
  assert.equal(payload(call).expected_revision, 5)
  assert.equal(payload(call).schema_format, 'json-schema-2020-12')
  call.respond({ detail: 'changed' }, 409); await panel.flush()
  assert.ok(panel.text().includes('当前草稿仍保留'))
  assert.ok(code(panel, 'Python 脚本').props.value.includes('value + 1'))
  assert.equal(code(panel, '入参契约 JSON').props.value, '{"type":"object","required":["value"]}')
  assert.ok(!panel.button('保存脚本技能').props.disabled)
})

test('failed current read cannot fall back to stale list metadata and overwrite a script', async t => {
  const panel = mountComponent(t, editor, 'ScriptSkillEditor', { botId: 'agent', skill, onSaved: () => {}, onClose: () => {} }, [portal])
  panel.sent[0].respond({ detail: 'read failed' }, 503); await panel.flush()
  assert.ok(panel.button('保存脚本技能').props.disabled)
  panel.button('保存脚本技能').props.onClick(); await panel.flush()
  assert.equal(panel.sent.length, 1)
})

test('invalid schema is rejected before any script write', async t => {
  const panel = mountComponent(t, editor, 'ScriptSkillEditor', { botId: 'agent', skill, onSaved: () => {}, onClose: () => {} }, [portal])
  panel.sent[0].respond({ skill }); await panel.flush()
  change(panel, code(panel, '入参契约 JSON'), '[]')
  await panel.click('保存脚本技能')
  assert.equal(panel.sent.length, 1)
  assert.ok(panel.text().includes('JSON 对象'))
})

test('identity changes and unmount fence script save callbacks', async t => {
  let saved = 0
  const panel = mountComponent(t, editor, 'ScriptSkillEditor', { botId: 'agent', skill, onSaved: () => saved++, onClose: () => {} }, [portal])
  panel.sent[0].respond({ skill }); await panel.flush()
  await panel.click('保存脚本技能')
  const call = panel.sent.at(-1)
  panel.changeIdentity('another-user')
  panel.unmount()
  call.respond({ skill }); await panel.flush()
  assert.equal(saved, 0)
})

test('direct argument debug pins the displayed revision and grants no implicit approvals', async t => {
  const panel = mountComponent(t, editor, 'ScriptSkillDirectTest', { botId: 'agent', name: 'report', revision: 7 }, [portal])
  change(panel, code(panel, '直接调试参数 JSON'), '{"value":7}')
  const run = panel.button('执行参数调试').props.onClick
  run(); run(); await panel.flush()
  assert.equal(panel.sent.length, 1)
  assert.equal(panel.sent[0].url, '/api/agent/bots/agent/script-skills/report/run')
  assert.deepEqual(payload(panel.sent[0]), { kwargs: { value: 7 }, expected_revision: 7 })
  panel.sent[0].respond({ success: true, result: 14 }); await panel.flush()
  assert.ok(panel.text().includes('14'))
})

async function historyPanel(t) {
  const panel = mountComponent(t, review, 'ScriptSkillReview', { botId: 'agent', name: 'report', sourceRevision: 3, source: 'current-source', actions: 'current-actions' })
  panel.sent[0].respond({ versions: [{ revision: 3 }, { revision: 2 }, { revision: 1 }] }); await panel.flush()
  return panel
}
function selectRevision(panel, revision) {
  by(panel, e => e.props['aria-label'] === '脚本历史版本').props.onChange({ target: { value: String(revision) } })
  panel.render()
}
test('history shows selected complete source and fences late source for another version', async t => {
  const panel = await historyPanel(t)
  const latest = panel.sent.find(e => e.url.endsWith('/versions/3'))
  selectRevision(panel, 2)
  assert.ok(latest.options.signal.aborted)
  const selected = panel.sent.find(e => e.url.endsWith('/versions/2'))
  selected.respond({ skill: { ...skill, revision: 2, code: 'historical-full-source' } }); await panel.flush()
  latest.respond({ skill: { ...skill, revision: 3, code: 'stale-latest-source' } }); await panel.flush()
  assert.equal(code(panel, '版本 2 完整源码').props.value, 'historical-full-source')
  assert.ok(!panel.text().includes('current-actions'))
  assert.ok(!panel.elements().some(e => e.type === 'ScriptSkillDirectTest'))
})

test('fresh current source enables debug even when the drawer metadata came from an older read', async t => {
  const panel = mountComponent(t, review, 'ScriptSkillReview', { botId: 'agent', name: 'report', sourceRevision: 1, actions: 'old-actions' })
  panel.sent[0].respond({ versions: [{ revision: 2 }, { revision: 1 }] }); await panel.flush()
  panel.sent.find(e => e.url.endsWith('/versions/2')).respond({ skill: { ...skill, revision: 2 } }); await panel.flush()
  const debug = by(panel, e => e.type === 'ScriptSkillDirectTest')
  assert.equal(debug.props.revision, 2)
  assert.ok(!panel.text().includes('old-actions'))
})

for (const action of ['rollback', 'archive']) test('history confirmation targets the selected revision: ' + action, async t => {
  const panel = await historyPanel(t)
  selectRevision(panel, 1)
  panel.sent.find(e => e.url.endsWith('/versions/1')).respond({ skill: { ...skill, revision: 1 } }); await panel.flush()
  await panel.click(action === 'rollback' ? '回滚到此版本' : '归档此历史版本')
  assert.equal(panel.sent.filter(e => e.method !== 'GET').length, 0)
  by(panel, e => e.type === 'ConfirmationDialog').props.onConfirm(); await panel.flush()
  const call = panel.sent.at(-1)
  if (action === 'rollback') {
    assert.equal(call.url, '/api/agent/bots/agent/script-skills/report/rollback')
    assert.deepEqual(payload(call), { revision: 1, expected_revision: 3 })
  } else {
    assert.equal(call.url, '/api/agent/bots/agent/script-skills/report/versions/1')
    assert.equal(call.method, 'DELETE')
  }
  call.respond({ success: true }); await panel.flush()
})

const asset = { id: 'package-one', kind: 'skill_package', name: 'reports', visibility: 'personal', version: 4, owned: true, enabled: true, credentials: {}, config: {}, install: null }
const managerModules = [portal, ['lucide-react', { X: 'X', Loader2: 'Loader2', ChevronDown: 'ChevronDown' }],
  ['./McpObservationPanel', { McpObservationPanel: 'McpObservationPanel' }], ['./McpCapacityPanel', { McpCapacityPanel: 'McpCapacityPanel' }], ['./ExtensionMarketPanel', { ExtensionMarketPanel: 'ExtensionMarketPanel' }]]
async function packagePanel(t, props = {}, admin = false) {
  const panel = mountComponent(t, manager, 'ExtensionManagerDialog', { botId: 'agent', onClose: () => {}, ...props }, managerModules)
  async function settle() {
    for (let i = 0; i < 5; i++) {
      for (const call of panel.sent.filter(c => !c.settled && c.method === 'GET')) {
        if (call.url === '/api/extensions') call.respond({ assets: [asset], can_manage_templates: admin })
        else if (call.url.endsWith('/bindings')) call.respond({ personal: [], templates: [] })
        else if (call.url.endsWith('/runtimes')) call.respond({ profiles: [], container_enabled: false })
        else if (call.url.endsWith('/storage')) call.respond({ personal: {}, limits: {} })
        else if (call.url.includes('/jobs?')) call.respond({ jobs: [] })
        else if (call.url.endsWith('/versions')) call.respond({ versions: [{ id: 'version-four', digest: 'a'.repeat(64), manifest: { files: { 'SKILL.md': { size: 50 }, 'scripts/run.py': { size: 20 } } } }] })
        else assert.fail(call.url)
      }
      await panel.flush()
    }
  }
  await settle()
  return { panel, settle }
}

test('manager defaults to skill packages and exact package jump reads that package only', async t => {
  const { panel } = await packagePanel(t, { initialPackage: asset.id })
  assert.equal(by(panel, e => e.props.id === 'extension-tab-skill_package').props['aria-selected'], true)
  assert.ok(panel.sent.some(c => c.url === '/api/extensions/skill-packages/package-one/versions'))
  assert.equal(panel.sent.filter(c => c.method !== 'GET').length, 0)
  assert.ok(panel.text().includes('编辑 SKILL.md'))
})

test('script conversion opens an unsaved package draft with its complete files and no auto install', async t => {
  const draft = { markdown: '---\nname: draft\ndescription: Draft\n---\nInstructions\n', files: { 'scripts/run.py': skill.code } }
  const { panel } = await packagePanel(t, { initialDraft: draft })
  assert.equal(by(panel, e => e.type === 'MarkdownEditor').props.value, draft.markdown)
  assert.equal(panel.sent.filter(c => c.method !== 'GET').length, 0)
  await panel.click('保存技能包')
  const call = panel.sent.at(-1)
  assert.equal(call.url, '/api/extensions/skill-packages')
  assert.equal(payload(call).visibility, 'personal')
  assert.deepEqual(payload(call).files, draft.files)
  assert.equal(payload(call).markdown, draft.markdown)
  call.respond({ detail: 'try again' }, 503); await panel.flush()
  assert.equal(by(panel, e => e.type === 'MarkdownEditor').props.value, draft.markdown)
})

test('Markdown edit uses asset CAS without reconstructing or dropping other package files', async t => {
  const { panel } = await packagePanel(t, { initialPackage: asset.id })
  await panel.click('编辑 SKILL.md')
  const read = panel.sent.at(-1)
  assert.ok(read.url.includes('version-four') && read.url.includes('SKILL.md'))
  read.respond({ text: '---\nname: reports\ndescription: Reports\n---\nOriginal\n' }); await panel.flush()
  by(panel, e => e.type === 'MarkdownEditor').props.onChange('updated markdown'); panel.render()
  await panel.click('发布新版本')
  const call = panel.sent.at(-1)
  assert.equal(call.url, '/api/extensions/skill-packages/package-one/markdown')
  assert.equal(call.method, 'PUT')
  assert.deepEqual(payload(call), { markdown: 'updated markdown', expected_version: 4 })
  call.respond({ detail: 'version conflict' }, 409); await panel.flush()
  assert.equal(by(panel, e => e.type === 'MarkdownEditor').props.value, 'updated markdown')
})
