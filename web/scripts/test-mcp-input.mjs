/**
 * Run: rtk proxy node web/scripts/test-mcp-input.mjs
 * Compiles the actual TSX in memory with existing Vite. The hooks/JSX host
 * controls promise completion and time; no DOM, network, config or user data.
 */
import assert from 'node:assert/strict'
import { fileURLToPath } from 'node:url'
import { setImmediate as nextTurn } from 'node:timers/promises'
import { test } from 'node:test'
import vm from 'node:vm'
import { build } from 'vite'

const componentPath = fileURLToPath(new URL('../src/components/panels/agent/McpInputCard.tsx', import.meta.url))
const built = await build({
  configFile: false,
  root: fileURLToPath(new URL('../', import.meta.url)),
  publicDir: false,
  logLevel: 'silent',
  build: {
    write: false, emptyOutDir: false, minify: false, sourcemap: false,
    lib: { entry: componentPath, formats: ['cjs'] },
    rollupOptions: { external: (_id, importer) => Boolean(importer) },
  },
})
const output = (Array.isArray(built) ? built : [built]).flatMap(bundle => bundle.output)
assert.equal(output.length, 1, 'Expected one component chunk, with no runtime imports bundled')
assert.equal(output[0].type, 'chunk')
const compiledComponent = new vm.Script(output[0].code, { filename: componentPath })
const START = 1800000000000
const formSchema = (properties = {}, required = []) => ({ type: 'object', properties, required })
const request = (overrides = {}) => ({
  id: 'synthetic-input-one', run_id: 'synthetic-run-one', bot_id: 'synthetic-bot',
  asset_id: 'synthetic-connection', asset_name: '测试连接', message: '请选择本次请求使用的信息。',
  mode: 'form', schema: formSchema(), expires_at: START / 1000 + 60, state: 'waiting',
  ...overrides,
})

function mountCard(t, initial = request()) {
  const hooks = [], effects = [], calls = [], timers = new Map()
  let props = { request: structuredClone(initial), onRespond }, cursor = 0, dirty = true, mounted = true
  let clock = START, timerId = 0, tree
  class TestDate extends Date { static now() { return clock } }

  function onRespond(id, action, content) {
    return new Promise((resolve, reject) => {
      const call = { id, action, content: content === undefined ? undefined : structuredClone(content), settled: false }
      function settle(callback, value) {
        assert.ok(!call.settled, 'Response already settled')
        call.settled = true
        callback(value)
      }
      call.resolve = () => settle(resolve)
      call.reject = () => settle(reject, new Error('synthetic callback failure'))
      calls.push(call)
    })
  }
  function hook(kind, initialize) {
    const index = cursor++
    if (!hooks[index]) hooks[index] = { kind, ...initialize(index) }
    assert.equal(hooks[index].kind, kind, 'Hook order changed')
    return hooks[index]
  }
  const react = {
    useState(initialValue) {
      const slot = hook('state', () => ({ value: typeof initialValue === 'function' ? initialValue() : initialValue }))
      return [slot.value, update => {
        assert.ok(mounted, 'A stale completion updated an unmounted component')
        const value = typeof update === 'function' ? update(slot.value) : update
        if (!Object.is(value, slot.value)) { slot.value = value; dirty = true }
      }]
    },
    useRef(initialValue) { return hook('ref', () => ({ current: initialValue })) },
    useId() { return hook('id', index => ({ value: `synthetic-input-${index}` })).value },
    useEffect(effect, dependencies) {
      const slot = hook('effect', () => ({ dependencies: undefined, cleanup: undefined }))
      if (dependencies === undefined || slot.dependencies === undefined || dependencies.length !== slot.dependencies.length
        || dependencies.some((value, index) => !Object.is(value, slot.dependencies[index]))) {
        effects.push(() => { slot.cleanup?.(); slot.cleanup = effect() })
        slot.dependencies = dependencies?.slice()
      }
    },
  }
  const jsx = (type, elementProps) => ({ type, props: elementProps || {} })
  const modules = new Map([
    ['react', react], ['react/jsx-runtime', { jsx, jsxs: jsx, Fragment: Symbol('Fragment') }],
    ['@/components/ui/button', { Button: 'button' }],
  ])
  const exports = {}
  compiledComponent.runInNewContext({
    exports, module: { exports },
    require(id) { assert.ok(modules.has(id), `Unexpected runtime import: ${id}`); return modules.get(id) },
    AbortController, TextEncoder, URL, Date: TestDate,
    setTimeout(callback, delay) { const id = ++timerId; timers.set(id, { callback, at: clock + delay }); return id },
    clearTimeout(id) { timers.delete(id) },
    fetch() { assert.fail('The input card must not access the network') },
    window: { open() { assert.fail('The input card must never open a page automatically') } },
  })
  assert.equal(typeof exports.McpInputCard, 'function')

  function render() {
    for (let iteration = 0; dirty || effects.length; iteration++) {
      assert.ok(iteration < 25, 'Component effects did not settle')
      dirty = false; cursor = 0
      tree = exports.McpInputCard(props)
      while (effects.length) effects.shift()()
    }
  }
  async function flush() { await nextTurn(); if (mounted) render() }
  function elements(node = tree) {
    if (!node || typeof node !== 'object') return []
    return [node, ...[node.props.children].flat(Infinity).filter(child => child && typeof child === 'object').flatMap(child => elements(child))]
  }
  function text(node) {
    if (node === undefined || node === null || typeof node === 'boolean') return ''
    if (Array.isArray(node)) return node.map(text).join(' ')
    return typeof node === 'object' ? text(node.props.children) : String(node)
  }
  function button(label) {
    const matches = elements().filter(node => node.type === 'button' && text(node.props.children) === label)
    assert.equal(matches.length, 1, `Expected one button: ${label}`)
    return matches[0]
  }
  function control(name, optionValue) {
    const matches = elements().filter(node => ['input', 'select'].includes(node.type) && node.props.name === name
      && (optionValue === undefined || node.props.value === optionValue))
    assert.equal(matches.length, 1, `Expected one input: ${name}${optionValue === undefined ? '' : '/' + optionValue}`)
    return matches[0]
  }
  function change(name, value) {
    const selected = control(name)
    assert.ok(!selected.props.disabled)
    selected.props.onChange({ target: { value } })
    render()
  }
  function selectOption(name, title) {
    const select = control(name)
    const options = elements(select).filter(node => node.type === 'option' && text(node.props.children) === title)
    assert.equal(options.length, 1, `Missing option: ${title}`)
    change(name, options[0].props.value)
  }
  function check(name, value, checked) { control(name, value).props.onChange({ target: { checked } }); render() }
  function submitWithoutRendering() {
    const form = elements().find(node => node.type === 'form')
    assert.ok(form, 'No waiting form')
    form.props.onSubmit({ preventDefault() {} })
  }
  async function submit() { submitWithoutRendering(); render(); await flush() }
  async function click(label) {
    const selected = button(label)
    assert.ok(!selected.props.disabled, `Button is disabled: ${label}`)
    if (selected.props.type === 'submit') submitWithoutRendering()
    else selected.props.onClick()
    render(); await flush()
  }
  function rerender(overrides) { props = { ...props, request: { ...props.request, ...overrides } }; dirty = true; render() }
  function unmount() {
    for (const slot of hooks) if (slot.kind === 'effect') { slot.cleanup?.(); slot.cleanup = undefined }
    mounted = false
    assert.equal(timers.size, 0, 'Expiry timer leaked after unmount')
  }
  t.after(() => { if (mounted) unmount() })
  render()
  return {
    calls, elements, button, control, change, selectOption, check, submit, submitWithoutRendering, click, flush, rerender, unmount,
    text: () => text(tree),
    render,
    advance(milliseconds, fireTimers = true) {
      clock += milliseconds
      if (fireTimers) {
        for (let iteration = 0; iteration < 25; iteration++) {
          const due = [...timers].filter(([, timer]) => timer.at <= clock)
          if (!due.length) break
          for (const [id, timer] of due) { timers.delete(id); timer.callback() }
          assert.ok(iteration < 24, 'Expiry timer did not settle')
        }
      }
      render()
    },
  }
}

test('remote defaults are ignored and untouched optional fields are omitted', async t => {
  const card = mountCard(t, request({ schema: formSchema({
    note: { type: 'string', default: 'do not prefill' }, amount: { type: 'number', default: 7 },
    agreed: { type: 'boolean', default: true }, choice: { type: 'string', enum: ['red', 'blue'], default: 'red' },
    titled: { type: 'string', oneOf: [{ const: 'one', title: '第一项' }], default: 'one' },
    tags: { type: 'array', items: { type: 'string', enum: ['a', 'b'] }, default: ['a'] },
  }) }))
  for (const name of ['note', 'amount', 'agreed', 'choice', 'titled']) assert.equal(card.control(name).props.value, '')
  assert.equal(card.control('tags', 'a').props.checked, false)
  await card.submit()
  assert.equal(card.calls.length, 1)
  assert.deepEqual(card.calls[0].content, {})
})

for (const [format, value, hint] of [
  ['date', '2028-02-29', '日期，例如'],
  ['date-time', '2026-11-13T09:30:00+08:00', '日期时间，含时区'],
  ['email', 'person+test@example.com', '电子邮箱，例如'],
  ['uri', 'urn:example:record', '完整地址，例如'],
]) {
  test(`string format ${format} is an accessible hint and preserves the explicit string`, async t => {
    const card = mountCard(t, request({ schema: formSchema({
      value: { type: 'string', format, default: value, description: '服务提供方说明' },
    }, ['value']) }))
    assert.equal(card.control('value').props.type, 'text', 'Date/time and URI strings must not be rewritten by a native picker')
    assert.equal(card.control('value').props.value, '', 'A formatted default is metadata, not an answer')
    assert.ok(card.text().includes(hint))
    const describedBy = card.control('value').props['aria-describedby'].split(' ')
    assert.equal(describedBy.length, 2)
    assert.ok(describedBy.every(id => card.elements().some(element => element.props.id === id)))
    await card.submit()
    assert.equal(card.calls.length, 0, 'A default must not satisfy a required formatted field')
    card.change('value', value)
    await card.submit()
    assert.deepEqual(card.calls[0].content, { value })
  })
}

test('untouched optional formats and enumNames defaults are all omitted', async t => {
  const card = mountCard(t, request({ schema: formSchema({
    date: { type: 'string', format: 'date', default: '2026-11-13' },
    instant: { type: 'string', format: 'date-time', default: '2026-11-13T09:30:00Z' },
    email: { type: 'string', format: 'email', default: 'person@example.com' },
    uri: { type: 'string', format: 'uri', default: 'https://example.com/' },
    choice: { type: 'string', enum: ['a', 'b'], enumNames: ['甲', '乙'], default: 'a' },
  }) }))
  for (const name of ['date', 'instant', 'email', 'uri', 'choice']) assert.equal(card.control(name).props.value, '')
  await card.submit()
  assert.deepEqual(card.calls[0].content, {})
})

test('enumNames maps only display titles and sends enum values as literal data', async t => {
  const markup = '<svg onload=alert(1)> **literal title**'
  const card = mountCard(t, request({ schema: formSchema({
    choice: { type: 'string', enum: ['value-a', 'value-b'], enumNames: ['显示标题', markup], default: 'value-a' },
  }, ['choice']) }))
  assert.equal(card.control('choice').props.value, '')
  assert.ok(card.text().includes(markup))
  assert.ok(!card.elements().some(element => element.type === 'svg' || element.props.dangerouslySetInnerHTML))
  card.selectOption('choice', markup)
  await card.submit()
  assert.deepEqual(card.calls[0].content, { choice: 'value-b' })
})

test('format validation remains a server decision and rejected replies remain editable', async t => {
  const card = mountCard(t, request({ schema: formSchema({ value: { type: 'string', format: 'date' } }, ['value']) }))
  card.change('value', 'not-a-date')
  await card.submit()
  assert.deepEqual(card.calls[0].content, { value: 'not-a-date' })
  card.calls[0].reject(); await card.flush()
  assert.equal(card.control('value').props.value, 'not-a-date')
  assert.ok(card.text().includes('请重试'))
  assert.ok(!card.button('发送').props.disabled)
  card.change('value', '2026-11-13')
  await card.submit()
  assert.deepEqual(card.calls[1].content, { value: '2026-11-13' })
})

test('required false is an explicit selection; optional false, zero and blank numbers keep their meaning', async t => {
  const card = mountCard(t, request({ schema: formSchema({
    requiredFlag: { type: 'boolean' }, optionalFlag: { type: 'boolean' },
    count: { type: 'integer' }, blank: { type: 'number' }, choice: { type: 'string', enum: ['a', 'b'] },
  }, ['requiredFlag', 'choice']) }))
  await card.submit()
  assert.equal(card.calls.length, 0)
  assert.ok(card.text().includes('requiredFlag'))
  card.selectOption('requiredFlag', '否')
  card.selectOption('optionalFlag', '否')
  card.change('count', '0'); card.change('blank', '   ')
  await card.submit()
  assert.equal(card.calls.length, 0, 'A required enum must not select its first value implicitly')
  card.selectOption('choice', 'b')
  await card.submit()
  assert.deepEqual(card.calls[0].content, { requiredFlag: false, optionalFlag: false, count: 0, choice: 'b' })
})

test('string enum empty const is distinct from no selection; oneOf titles send their const', async t => {
  const card = mountCard(t, request({ schema: formSchema({
    choice: { type: 'string', enum: ['', 'x'] },
    titled: { type: 'string', oneOf: [{ const: 'id-one', title: '第一项' }, { const: 'id-two', title: '第二项' }] },
  }, ['choice', 'titled']) }))
  card.selectOption('choice', '选项 1'); card.selectOption('titled', '第二项')
  await card.submit()
  assert.deepEqual(card.calls[0].content, { choice: '', titled: 'id-two' })
})

test('UTF-8 JSON replies are limited to 8 KiB, including keys and escaping', async t => {
  const card = mountCard(t, request({ schema: formSchema({ note: { type: 'string' } }) }))
  const overhead = Buffer.byteLength(JSON.stringify({ note: '' }))
  card.change('note', '中'.repeat(Math.floor((8192 - overhead) / 3) + 1))
  await card.submit()
  assert.equal(card.calls.length, 0)
  assert.ok(card.text().includes('8 KiB'))
  card.change('note', 'x'.repeat(8192 - overhead))
  await card.submit()
  assert.equal(card.calls.length, 1)
  assert.equal(Buffer.byteLength(JSON.stringify(card.calls[0].content)), 8192)
})

for (const [type, raw] of [['number', ''], ['number', '   '], ['number', 'false'], ['number', 'NaN'],
  ['number', 'Infinity'], ['number', '1e999'], ['number', '0x10'], ['integer', '1.5'], ['integer', '9007199254740993']]) {
  test(`rejects ${type} input ${JSON.stringify(raw)} without coercion`, async t => {
    const card = mountCard(t, request({ schema: formSchema({ value: { type } }, ['value']) }))
    card.change('value', raw)
    await card.submit()
    assert.equal(card.calls.length, 0)
    assert.ok(card.elements().some(element => element.props.role === 'alert'))
    assert.ok(!card.button('发送').props.disabled)
  })
}

test('string, numeric and array bounds are enforced before any callback', async t => {
  const card = mountCard(t, request({ schema: formSchema({
    text: { type: 'string', minLength: 2, maxLength: 3 }, number: { type: 'number', minimum: -1, maximum: 1 },
    tags: { type: 'array', items: { type: 'string', enum: ['a', 'b', 'c'] }, minItems: 1, maxItems: 2 },
  }, ['text', 'number', 'tags']) }))
  card.change('text', 'a'); card.change('number', '0')
  await card.submit(); assert.equal(card.calls.length, 0)
  card.change('text', 'abcd')
  await card.submit(); assert.equal(card.calls.length, 0)
  card.change('text', '😀😀'); card.change('number', '-2')
  await card.submit(); assert.equal(card.calls.length, 0)
  card.change('number', '2')
  await card.submit(); assert.equal(card.calls.length, 0)
  card.change('number', '-1')
  await card.submit(); assert.equal(card.calls.length, 0)
  for (const tag of ['a', 'b', 'c']) card.check('tags', tag, true)
  await card.submit(); assert.equal(card.calls.length, 0)
  card.check('tags', 'c', false)
  await card.submit()
  assert.deepEqual(card.calls[0].content, { text: '😀😀', number: -1, tags: ['a', 'b'] })
})

test('clearing optional fields omits them instead of sending empty or false defaults', async t => {
  const card = mountCard(t, request({ schema: formSchema({
    text: { type: 'string' }, flag: { type: 'boolean' }, choice: { type: 'string', enum: ['x'] },
    tags: { type: 'array', items: { type: 'string', enum: ['x'] } },
  }) }))
  card.change('text', 'x'); card.change('text', '')
  card.selectOption('flag', '是'); card.selectOption('flag', '请选择')
  card.selectOption('choice', 'x'); card.selectOption('choice', '请选择')
  card.check('tags', 'x', true); card.check('tags', 'x', false)
  await card.submit()
  assert.deepEqual(card.calls[0].content, {})
})

test('duplicates are fenced synchronously and after a successful reply', async t => {
  const card = mountCard(t)
  card.submitWithoutRendering(); card.submitWithoutRendering()
  assert.equal(card.calls.length, 1, 'Repeated events before render must not submit twice')
  card.render()
  assert.ok(card.button('正在发送…').props.disabled)
  assert.ok(card.button('拒绝').props.disabled)
  card.calls[0].resolve(); await card.flush()
  assert.ok(card.text().includes('已发送'))
  assert.equal(card.elements().filter(element => element.type === 'form').length, 0)
})

test('failed responses release busy, retain the form, and permit an explicit retry', async t => {
  const card = mountCard(t, request({ schema: formSchema({ note: { type: 'string' } }) }))
  card.change('note', 'synthetic value')
  await card.submit()
  card.calls[0].reject(); await card.flush()
  assert.ok(card.text().includes('请重试'))
  assert.ok(!card.button('发送').props.disabled)
  assert.equal(card.control('note').props.value, 'synthetic value')
  await card.submit()
  assert.equal(card.calls.length, 2)
  assert.deepEqual(card.calls[1].content, { note: 'synthetic value' })
  card.calls[1].resolve(); await card.flush()
  assert.ok(card.text().includes('已发送'))
})

for (const [label, action, status] of [['拒绝', 'decline', '已拒绝'], ['取消', 'cancel', '已取消']]) {
  test(`${label} sends no form values and requires an explicit click`, async t => {
    const card = mountCard(t, request({ schema: formSchema({ note: { type: 'string' } }, ['note']) }))
    assert.equal(card.calls.length, 0)
    card.change('note', 'do not send on rejection')
    await card.click(label)
    assert.equal(card.calls[0].action, action)
    assert.equal(card.calls[0].content, undefined)
    card.calls[0].resolve(); await card.flush()
    assert.ok(card.text().includes(status))
  })
}

test('expiry updates the UI and prevents every response action', async t => {
  const card = mountCard(t, request({ expires_at: START / 1000 + 1 }))
  card.advance(1000)
  assert.ok(card.text().includes('请求已过期'))
  assert.equal(card.elements().filter(element => element.type === 'form').length, 0)
  assert.equal(card.calls.length, 0)
})

test('expiry is checked at submission even when the expiry timer has not fired', async t => {
  const card = mountCard(t, request({ expires_at: START / 1000 + 1 }))
  card.advance(1000, false)
  await card.submit()
  assert.equal(card.calls.length, 0)
  assert.ok(card.text().includes('请求已过期'))
})

for (const outcome of ['resolve', 'reject']) {
  test(`switching request resets inputs and ignores a late ${outcome}`, async t => {
    const schema = formSchema({ note: { type: 'string' } })
    const card = mountCard(t, request({ schema }))
    card.change('note', 'old request contents'); await card.submit()
    card.rerender({ id: 'synthetic-input-two', run_id: 'synthetic-run-two', schema })
    assert.equal(card.control('note').props.value, '')
    assert.ok(!card.button('发送').props.disabled)
    card.change('note', 'new request contents')
    card.calls[0][outcome](); await card.flush()
    assert.equal(card.control('note').props.value, 'new request contents')
    assert.ok(!card.text().includes('已发送'))
    assert.ok(!card.text().includes('请重试'))
    await card.submit()
    assert.equal(card.calls[1].id, 'synthetic-input-two')
    assert.deepEqual(card.calls[1].content, { note: 'new request contents' })
  })
}

test('an old completion cannot unlock the new request while its response is pending', async t => {
  const card = mountCard(t)
  await card.submit()
  card.rerender({ id: 'synthetic-input-two' })
  await card.submit()
  card.calls[0].resolve(); await card.flush()
  assert.ok(card.button('正在发送…').props.disabled)
  card.submitWithoutRendering()
  assert.equal(card.calls.length, 2)
  card.calls[1].resolve(); await card.flush()
  assert.ok(card.text().includes('已发送'))
})

test('unmount fences completion and clears the expiry timer', async t => {
  const card = mountCard(t)
  await card.submit()
  card.unmount()
  card.calls[0].reject(); await card.flush()
})

test('URL mode is a passive external link, with explicit completion and no form content', async t => {
  const card = mountCard(t, request({ mode: 'url', url: 'https://synthetic.example/continue' }))
  assert.equal(card.calls.length, 0)
  const links = card.elements().filter(element => element.type === 'a')
  assert.equal(links.length, 1)
  assert.equal(links[0].props.href, 'https://synthetic.example/continue')
  assert.equal(links[0].props.target, '_blank')
  assert.equal(links[0].props.rel, 'noopener noreferrer')
  assert.equal(links[0].props.referrerPolicy, 'no-referrer')
  let prevented = false
  links[0].props.onClick({ preventDefault() { prevented = true } })
  assert.equal(prevented, false)
  assert.equal(card.calls.length, 0, 'Opening a link must not implicitly accept the request')
  await card.click('确认完成')
  assert.equal(card.calls[0].action, 'accept')
  assert.equal(card.calls[0].content, undefined)
})

for (const url of ['http://synthetic.example/continue', 'javascript:alert(1)', 'data:text/html,synthetic', '/relative', 'https://user:secret@synthetic.example/']) {
  test(`URL mode rejects unsafe link ${JSON.stringify(url)}`, async t => {
    const card = mountCard(t, request({ mode: 'url', url }))
    assert.equal(card.elements().filter(element => element.type === 'a').length, 0)
    assert.ok(card.button('确认完成').props.disabled)
    await card.click('拒绝')
    assert.equal(card.calls[0].action, 'decline')
  })
}

test('message, field descriptions and choices stay literal text', async t => {
  const markup = '<img src=x onerror=alert(1)> **untrusted**'
  const card = mountCard(t, request({ message: markup, asset_name: markup, schema: formSchema({
    note: { type: 'string', title: markup, description: markup, oneOf: [{ const: 'x', title: markup }] },
  }) }))
  assert.ok(card.text().includes(markup))
  assert.ok(card.elements().every(element => !element.props.dangerouslySetInnerHTML))
  assert.ok(!card.elements().some(element => ['img', 'script', 'iframe'].includes(element.type)))
  assert.ok(card.text().includes('由外部服务请求，勿填写密码/令牌'))
  assert.ok(card.text().includes('过期时间'))
})

const unsupported = [
  ['nested', formSchema({ nested: { type: 'object', properties: {} } })],
  ['$ref', formSchema({ value: { $ref: '#/definitions/value' } })],
  ['pattern', formSchema({ value: { type: 'string', pattern: 'a+' } })],
  ['unknown format', formSchema({ value: { type: 'string', format: 'password' } })],
  ['enumNames without enum', formSchema({ value: { type: 'string', enumNames: ['A'] } })],
  ['enumNames length mismatch', formSchema({ value: { type: 'string', enum: ['a', 'b'], enumNames: ['A'] } })],
  ['nonstring enumNames', formSchema({ value: { type: 'string', enum: ['a'], enumNames: [1] } })],
  ['enumNames with oneOf', formSchema({ value: { type: 'string', oneOf: [{ const: 'a' }], enumNames: ['A'] } })],
  ['thirteen fields', formSchema(Object.fromEntries(Array.from({ length: 13 }, (_, index) => ['f' + index, { type: 'string' }])))],
  ['array without enum', formSchema({ value: { type: 'array', items: { type: 'string' } } })],
]
for (const [name, schema] of unsupported) {
  test(`unsupported ${name} fails closed without blocking decline/cancel`, async t => {
    const card = mountCard(t, request({ schema }))
    assert.ok(card.button('发送').props.disabled)
    await card.submit()
    assert.equal(card.calls.length, 0)
    await card.click('取消')
    assert.equal(card.calls[0].action, 'cancel')
  })
}

test('twelve safe fields are accepted and __proto__ remains a JSON own key', async t => {
  const properties = Object.fromEntries(Array.from({ length: 11 }, (_, index) => ['f' + index, { type: 'string' }]))
  Object.defineProperty(properties, '__proto__', { value: { type: 'string' }, enumerable: true })
  const card = mountCard(t, request({ schema: formSchema(properties) }))
  card.change('__proto__', 'synthetic data')
  await card.submit()
  assert.equal(card.calls.length, 1)
  assert.equal(Object.prototype.hasOwnProperty.call(card.calls[0].content, '__proto__'), true)
  assert.equal(card.calls[0].content.__proto__, 'synthetic data')
})

for (const state of ['answered', 'accepted', 'declined', 'cancelled', 'expired']) {
  test(`terminal ${state} renders without response controls`, async t => {
    const card = mountCard(t, request({ state }))
    assert.equal(card.elements().filter(element => element.type === 'form').length, 0)
    assert.equal(card.elements().filter(element => element.type === 'button').length, 0)
    assert.equal(card.calls.length, 0)
  })
}

for (const [mode, label] of [['roots', '共享本次目录'], ['sampling', '允许本次模型调用'], ['sampling-result', '发送给外部服务']]) {
  test(`${mode} has separate explicit consent and sends no caller-controlled payload`, async t => {
    const markup = '<img src=x onerror=alert(1)>'
    const card = mountCard(t, request({ mode, details: { model: 'synthetic', text: markup } }))
    assert.equal(card.calls.length, 0)
    assert.ok(card.text().includes(markup))
    assert.ok(!card.elements().some(element => ['img', 'script', 'iframe', 'a'].includes(element.type)))
    assert.ok(card.elements().every(element => !element.props.dangerouslySetInnerHTML))
    await card.click(label)
    assert.equal(card.calls[0].action, 'accept')
    assert.equal(card.calls[0].content, undefined)
    card.calls[0].reject(); await card.flush()
    assert.equal(card.button(label).props.disabled, false)
    await card.click('拒绝')
    assert.equal(card.calls[1].action, 'decline')
  })
}
