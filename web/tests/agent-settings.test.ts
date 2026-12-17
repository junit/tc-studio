import test from 'node:test'
import assert from 'node:assert/strict'
import {
  capabilityDraft, defaultWebPolicy, deploymentChanged, draftWebPolicy, effectiveCapability, modelChanged, policyChanged,
  saveSettings, settingsRequest, SettingsSaveError, SettingsValidationError, toggleCapability,
} from '../src/lib/agent-settings.ts'
import type { CapabilityCatalog, DeploymentNetwork, SaveSettingsOptions } from '../src/lib/agent-settings.ts'

function fixture() {
  const catalog: CapabilityCatalog = {
    version: 7, catalog_version: 'catalog-v1', disabled_ids: [], enabled_ids: [],
    web_read: structuredClone(defaultWebPolicy), capabilities: [
      { id: 'files', title: '文件', description: '', contexts: [], requires: [], enabled: {} },
      { id: 'pdf', title: 'PDF', description: '', contexts: [], requires: ['files'], enabled: {} },
      { id: 'reports', title: '报告', description: '', contexts: [], requires: ['pdf'], enabled: {} },
      { id: 'web_read', title: '网页', description: '', contexts: [], requires: [], enabled: {}, default_enabled: false },
    ],
  }
  const model = { provider: 'custom', model_name: 'model-a', base_url: 'https://example.test/v1', temperature: 0.2,
    max_steps: 30, context_budget: 32000, max_context_turns: 25, has_api_key: true, api_key_masked: '***' }
  const writes: { path: string; body: Record<string, unknown> }[] = []
  const acknowledged: string[] = []
  const options: SaveSettingsOptions = {
    model: { ...model }, savedModel: { ...model }, apiKey: '', catalog, draft: capabilityDraft(catalog),
    signal: new AbortController().signal,
    onPolicySaved: () => { acknowledged.push('policy') }, onModelSaved: () => { acknowledged.push('model') },
    fetcher: async (url, init) => {
      const body = JSON.parse(init!.body as string)
      writes.push({ path: String(url), body })
      return Response.json(String(url).endsWith('/capabilities') ? { ...catalog, ...body, version: 8 } : { success: true, config: body })
    },
  }
  return { catalog, model, writes, acknowledged, options }
}

test('unchanged settings do not write either persistence boundary', async () => {
  const { options, writes } = fixture()
  await saveSettings(options)
  assert.equal(writes.length, 0)
})

test('backend-valid lower model limits save unchanged numeric values', async () => {
  const { options, writes } = fixture()
  Object.assign(options.model, { max_steps: 1, context_budget: 1024, max_context_turns: 1 })
  await saveSettings(options)
  assert.equal(writes.length, 1)
  assert.equal(writes[0].body.max_steps, 1)
  assert.equal(writes[0].body.context_budget, 1024)
  assert.equal(writes[0].body.max_context_turns, 1)
})

test('public web mode and imported star save without enumerating sites and retain deny rules', async () => {
  for (const star of [false, true]) {
    const { options, writes } = fixture()
    options.draft = toggleCapability(options.catalog, options.draft, 'web_read', true)
    options.draft.webPolicy.mode = star ? 'allowlist' : 'all_public'
    options.draft.domainText = star ? '*' : ''
    options.draft.deniedDomainText = '*.blocked.example\nbad.example'
    assert.equal(draftWebPolicy(options.draft).mode, 'all_public')
    await saveSettings(options)
    assert.deepEqual(writes[0].body.web_read, { ...defaultWebPolicy, mode: 'all_public', denied_domains: ['*.blocked.example', 'bad.example'] })
  }
})

test('extension policy changes share the capability save and reject malformed domains before writing', async () => {
  const { options, writes } = fixture()
  options.draft.extensionPolicy.mode = 'allowlist'
  options.draft.extensionAllowedText = '*.example.com'
  options.draft.extensionDeniedText = 'bad.example.com'
  await saveSettings(options)
  assert.deepEqual(writes[0].body.extension_network, { mode: 'allowlist', allowed_domains: ['*.example.com'], denied_domains: ['bad.example.com'] })
  writes.length = 0
  options.draft.extensionDeniedText = 'https://bad.example.com/path'
  await assert.rejects(saveSettings(options), (error) => error instanceof SettingsValidationError && error.field === 'extension-denied')
  assert.equal(writes.length, 0)
})

test('selecting disabled after entering star cannot silently reenable extension access', async () => {
  const { options, writes } = fixture()
  options.draft.extensionAllowedText = '*'
  options.draft.extensionPolicy.mode = 'disabled'
  await saveSettings(options)
  assert.equal(writes.length, 1)
  assert.equal(writes[0].body.extension_network.mode, 'disabled')
  assert.deepEqual(writes[0].body.extension_network.allowed_domains, [])
})

function deploymentFixture(options: SaveSettingsOptions): DeploymentNetwork {
  const saved: DeploymentNetwork = { version: 2, values: { extension_private_origins: [], web_private_origins: [] },
    sources: { extension_private_origins: 'database', web_private_origins: 'default' }, proxy: '' }
  options.catalog.deployment_network = saved
  options.draft = capabilityDraft(options.catalog)
  return saved
}

test('deployment changes use their own CAS and the shared save acknowledges each boundary in order', async () => {
  const { options, writes, acknowledged } = fixture()
  deploymentFixture(options)
  options.draft.extensionOriginText = 'https://private.example'
  options.draft.extensionDeniedText = 'blocked.example'
  options.model.model_name = 'changed'
  options.onDeploymentSaved = () => { acknowledged.push('deployment') }
  assert.equal(deploymentChanged(options.catalog, options.draft), true)
  await saveSettings(options)
  assert.deepEqual(writes.map((entry) => entry.path), ['/api/agent/capabilities', '/api/agent/network/deployment', '/api/agent/config'])
  assert.equal(writes[1].body.expected_version, 2)
  assert.deepEqual(acknowledged, ['policy', 'deployment', 'model'])
})

test('locked deployment fields and invalid origins fail before any policy or model write', async () => {
  const { options, writes } = fixture()
  const saved = deploymentFixture(options)
  options.draft.extensionDeniedText = 'blocked.example'
  saved.sources.extension_private_origins = 'environment'
  options.draft.extensionOriginText = 'https://private.example'
  await assert.rejects(saveSettings(options), (error) => error instanceof SettingsValidationError && error.field === 'extension-origins')
  assert.equal(writes.length, 0)
  saved.sources.extension_private_origins = 'database'
  for (const invalid of ['https://private.example/path', 'https://*.example', 'https://%2A.example', 'https://user:synthetic@example', 'https://example\\path']) {
    options.draft.extensionOriginText = invalid
    await assert.rejects(saveSettings(options), SettingsValidationError)
  }
  options.draft.extensionOriginText = ''
  options.draft.webOriginText = 'http://private.example'
  await assert.rejects(saveSettings(options), SettingsValidationError)
  assert.equal(writes.length, 0)
})

test('origin validation also rejects a wildcard when the browser URL parser percent-encodes it', async context => {
  const NativeURL = URL
  context.mock.method(globalThis, 'URL', class extends NativeURL {
    get hostname() { return super.hostname.replaceAll('*', '%2A') }
  })
  const { options, writes } = fixture()
  deploymentFixture(options)
  options.draft.webOriginText = 'https://*.example.com'
  await assert.rejects(saveSettings(options), error => error instanceof SettingsValidationError && error.field === 'web-origins')
  assert.equal(writes.length, 0)
})

test('C-17 invalid web domains fail every save before policy, deployment or model writes', async () => {
  for (const field of ['domainText', 'deniedDomainText'] as const) {
    for (const invalid of ['127.0.0.1', '127.1', '[::1]', 'localhost', 'service.local', '*.service.internal', 'service.localhost', 'bad_label.example', '-bad.example', 'bad..example', 'a'.repeat(64) + '.example']) {
      const { options, writes } = fixture()
      options.model.model_name = 'changed'
      options.draft[field] = invalid
      await assert.rejects(saveSettings(options), error => error instanceof SettingsValidationError && error.page === 'web')
      assert.equal(writes.length, 0, `${field}: ${invalid}`)
    }
  }
})

test('C-17 invalid private web origins cannot leave policy half-saved', async () => {
  for (const invalid of ['https://127.0.0.1', 'https://[::1]', 'https://localhost', 'https://service.local', 'https://service.internal', 'https://service.localhost', 'https://bad_label.example', 'https://@private.example', 'https://private.example:0', 'https:private.example', 'https://private.example/path/..']) {
    const { options, writes } = fixture()
    deploymentFixture(options)
    options.draft.extensionDeniedText = 'blocked.example'
    options.draft.webOriginText = invalid
    options.model.model_name = 'changed'
    await assert.rejects(saveSettings(options), error => error instanceof SettingsValidationError && error.field === 'web-origins')
    assert.equal(writes.length, 0, invalid)
  }
})

test('C-17 canonical duplicate rules, invalid modes and ports are rejected before writing', async () => {
  for (const update of [
    (draft: SaveSettingsOptions['draft']) => { draft.domainText = 'Example.com\nexample.com.' },
    (draft: SaveSettingsOptions['draft']) => { draft.extensionAllowedText = 'Example.com\nexample.com.' },
    (draft: SaveSettingsOptions['draft']) => { draft.webPolicy.allowed_ports = [80] },
    (draft: SaveSettingsOptions['draft']) => { draft.webPolicy.mode = 'invalid' as any },
    (draft: SaveSettingsOptions['draft']) => { draft.webOriginText = 'https://Example.com\nhttps://example.com:443/' },
  ]) {
    const { options, writes } = fixture()
    deploymentFixture(options)
    update(options.draft)
    await assert.rejects(saveSettings(options), SettingsValidationError)
    assert.equal(writes.length, 0)
  }
})

test('C-17 valid IDNA web rules and extension-only private exceptions retain their distinct contracts', async () => {
  const { options, writes } = fixture()
  deploymentFixture(options)
  options.draft.domainText = '*.faß.example\n例子.测试'
  options.draft.extensionAllowedText = 'localhost\nservice.internal'
  options.draft.extensionOriginText = 'http://[::1]:8080\nhttp://localhost:9000'
  options.draft.webOriginText = 'https://private.example:443'
  await saveSettings(options)
  assert.equal(writes.length, 2)
})

test('deployment conflict preserves pending origins and acknowledges only an already saved scoped policy', async () => {
  const { options, acknowledged } = fixture()
  deploymentFixture(options)
  options.draft.extensionDeniedText = 'blocked.example'
  options.draft.extensionOriginText = 'https://private.example'
  const original = options.fetcher!
  options.fetcher = async (url, init) => String(url).endsWith('/deployment') ? Response.json({ detail: 'version conflict' }, { status: 409 }) : original(url, init)
  await assert.rejects(saveSettings(options), (error) => error instanceof SettingsSaveError && error.page === 'web' && error.partial && error.conflict)
  assert.deepEqual(acknowledged, ['policy'])
  assert.equal(options.draft.extensionOriginText, 'https://private.example')
})

test('all draft validation completes before the first write, including hidden network fields', async () => {
  const { options, writes } = fixture()
  options.model.model_name = 'changed'
  options.draft = toggleCapability(options.catalog, options.draft, 'web_read', true)
  await assert.rejects(saveSettings(options), (error) => error instanceof SettingsValidationError && error.page === 'web' && error.field === 'web-domains')
  assert.equal(writes.length, 0)
})

test('numeric zero is a valid temperature and blank or out-of-range fields are rejected', async () => {
  const { options, writes } = fixture()
  options.model.temperature = 0
  await saveSettings(options)
  assert.equal(writes[0].body.temperature, 0)
  for (const invalid of [NaN, -1, 2.1]) {
    options.model.temperature = invalid
    await assert.rejects(saveSettings(options), SettingsValidationError)
  }
  options.model.temperature = 0
  options.model.model_name = '   '
  await assert.rejects(saveSettings(options), SettingsValidationError)
})

test('one save coordinates policy CAS first, then model; the secret is only sent to its endpoint', async () => {
  const { options, writes, acknowledged } = fixture()
  options.draft = toggleCapability(options.catalog, options.draft, 'files', false)
  options.apiKey = ' synthetic-new-credential '
  await saveSettings(options)
  assert.deepEqual(writes.map((item) => item.path), ['/api/agent/capabilities', '/api/agent/config'])
  assert.equal(writes[0].body.expected_version, 7)
  assert.equal(writes[0].body.catalog_version, 'catalog-v1')
  assert.deepEqual(writes[0].body.disabled_ids, ['files'])
  assert.equal(writes[0].body.api_key, undefined)
  assert.equal(writes[1].body.api_key, options.apiKey.trim())
  assert.equal(writes[1].body.has_api_key, undefined)
  assert.equal(writes[1].body.api_key_masked, undefined)
  assert.deepEqual(acknowledged, ['policy', 'model'])
})

test('blank secret is omitted to preserve the existing backend credential contract', async () => {
  const { options, writes } = fixture()
  options.model.model_name = 'changed'
  await saveSettings(options)
  assert.equal(Object.hasOwn(writes[0].body, 'api_key'), false)
  assert.equal(writes.length, 1)
})

test('a policy version conflict prevents any model write and keeps the draft', async () => {
  const { options, acknowledged } = fixture()
  options.model.model_name = 'changed'
  options.draft = toggleCapability(options.catalog, options.draft, 'files', false)
  let calls = 0
  options.fetcher = async () => { calls++; return Response.json({ detail: 'conflict' }, { status: 409 }) }
  await assert.rejects(saveSettings(options), (error) => error instanceof SettingsSaveError && error.conflict && !error.partial)
  assert.equal(calls, 1)
  assert.deepEqual(acknowledged, [])
  assert.deepEqual(options.draft.disabledIds, ['files'])
  assert.equal(options.model.model_name, 'changed')
})

test('partial success advances only the acknowledged baseline; retry sends only the model', async () => {
  const { options, writes, acknowledged } = fixture()
  options.model.model_name = 'changed'
  options.draft = toggleCapability(options.catalog, options.draft, 'files', false)
  const fetcher = options.fetcher!
  options.onPolicySaved = (catalog) => {
    options.catalog = catalog
    options.draft = capabilityDraft(catalog)
    acknowledged.push('policy')
  }
  options.fetcher = async (url, init) => String(url).endsWith('/config')
    ? Response.json({ detail: 'disk unavailable' }, { status: 503 }) : fetcher(url, init)
  await assert.rejects(saveSettings(options), (error) => error instanceof SettingsSaveError && error.partial && error.page === 'model' && error.message.includes('能力与网络访问已保存'))
  assert.deepEqual(acknowledged, ['policy'])
  assert.equal(policyChanged(options.catalog, options.draft), false)
  assert.equal(modelChanged(options.model, options.savedModel, ''), true)
  options.fetcher = fetcher
  await saveSettings(options)
  assert.deepEqual(writes.map((item) => item.path), ['/api/agent/capabilities', '/api/agent/config'])
  assert.deepEqual(acknowledged, ['policy', 'model'])
})

test('network failure never acknowledges a write or changes a policy version', async () => {
  const { options, acknowledged } = fixture()
  options.draft = toggleCapability(options.catalog, options.draft, 'files', false)
  options.fetcher = async () => { throw new TypeError('Failed to fetch') }
  await assert.rejects(saveSettings(options), SettingsSaveError)
  assert.equal(options.catalog.version, 7)
  assert.deepEqual(acknowledged, [])
})

test('aborted late success cannot update either state callback', async () => {
  const { options, acknowledged } = fixture()
  const controller = new AbortController()
  options.signal = controller.signal
  options.model.model_name = 'changed'
  options.fetcher = async () => { controller.abort(); return Response.json({ success: true, config: options.model }) }
  await saveSettings(options)
  assert.deepEqual(acknowledged, [])
})

test('failed model confirmation is not treated as a successful save', async () => {
  const { options, acknowledged } = fixture()
  options.model.model_name = 'changed'
  options.fetcher = async () => Response.json({ success: false })
  await assert.rejects(saveSettings(options), SettingsSaveError)
  assert.deepEqual(acknowledged, [])
})

test('dependencies are resolved transitively without granting other capabilities', () => {
  const { options } = fixture()
  options.draft = toggleCapability(options.catalog, options.draft, 'files', false)
  assert.equal(effectiveCapability(options.catalog, options.draft, 'reports'), false)
  assert.equal(effectiveCapability(options.catalog, options.draft, 'web_read'), false)
  assert.deepEqual(options.draft.enabledIds, [])
})

test('default-off grant is explicit; disabling removes the grant and keeps network limits', () => {
  const { options } = fixture()
  options.draft.domainText = 'pages.example.test'
  options.draft = toggleCapability(options.catalog, options.draft, 'web_read', true)
  assert.deepEqual(options.draft.enabledIds, ['web_read'])
  options.draft = toggleCapability(options.catalog, options.draft, 'web_read', false)
  assert.deepEqual(options.draft.enabledIds, [])
  assert.deepEqual(options.draft.disabledIds, ['web_read'])
  assert.equal(options.draft.domainText, 'pages.example.test')
  assert.equal(options.catalog.web_read!.allowed_domains.length, 0)
})

test('API validation arrays and non-JSON failures produce readable errors', async () => {
  await assert.rejects(settingsRequest('/x', {}, async () => Response.json({ detail: [{ msg: 'invalid integer' }] }, { status: 422 })), /invalid integer/)
  await assert.rejects(settingsRequest('/x', {}, async () => new Response('bad gateway', { status: 502 })), /HTTP 502/)
})

test('known model length and domain-count limits are checked before any write', async () => {
  const { options, writes } = fixture()
  options.model.model_name = 'x'.repeat(257)
  await assert.rejects(saveSettings(options), SettingsValidationError)
  options.model.model_name = 'changed'
  options.draft.domainText = Array.from({ length: 65 }, (_, index) => `host${index}.example.test`).join('\n')
  await assert.rejects(saveSettings(options), SettingsValidationError)
  options.draft.domainText = ''
  options.apiKey = 'x'.repeat(4097)
  await assert.rejects(saveSettings(options), SettingsValidationError)
  assert.deepEqual(writes, [])
})

test('a hung request times out and explicitly reports uncertain server state', async (context) => {
  context.mock.timers.enable({ apis: ['setTimeout'] })
  const result = settingsRequest('/x', {}, async (_url, init) => new Promise<Response>((_resolve, reject) => {
    init!.signal!.addEventListener('abort', () => reject(new DOMException('aborted', 'AbortError')), { once: true })
  }))
  const assertion = assert.rejects(result, /请求超时，请重新载入核对服务器上的保存结果/)
  context.mock.timers.tick(30000)
  await assertion
})

test('summary_model_name and topic_idle_timeout_minutes validate bounds and trigger dirty saves', async () => {
  const { options, writes } = fixture()
  options.model.summary_model_name = 'x'.repeat(257)
  await assert.rejects(saveSettings(options), SettingsValidationError)

  options.model.summary_model_name = 'deepseek-lite'
  options.model.topic_idle_timeout_minutes = 10081
  await assert.rejects(saveSettings(options), SettingsValidationError)

  options.model.topic_idle_timeout_minutes = 180
  await saveSettings(options)
  assert.equal(writes.length, 1)
  assert.equal(writes[0].body.summary_model_name, 'deepseek-lite')
  assert.equal(writes[0].body.topic_idle_timeout_minutes, 180)
})
