import assert from 'node:assert/strict'
import { test } from 'node:test'
import { compileComponent, mountComponent } from './test-mcp-observation.mjs'

const compiled = await compileComponent('McpToolList')
const tool = (index, extra = {}) => ({ name: `tool_${String(index).padStart(2, '0')}`, description: `Description ${index}`, schema_digest: `digest-${index}`, inputSchema: { type: 'object' }, ...extra })
function mount(t, values = Array.from({ length: 53 }, (_, index) => tool(index)), overrides = {}) {
  let tools = values
  const changes = []
  const panel = mountComponent(t, compiled, 'McpToolList', { tools, disabled: false, hasOtherCapabilities: false,
    onPolicyChange(name, change) {
      changes.push({ name, change })
      tools = tools.map(item => item.name === name ? { ...item, policy: { risk: 'write', require_approval: true, ...item.policy, ...change } } : item)
      panel.rerender({ tools })
    }, ...overrides }, [['lucide-react', { Search: 'Search', X: 'X', ChevronDown: 'ChevronDown' }]])
  const field = label => panel.elements().find(element => element.props['aria-label'] === label)
  return { panel, field, changes, change(label, value) { field(label).props.onChange({ target: { value } }); panel.render() },
    names: () => panel.elements().filter(element => element.props['data-mcp-tool']).map(element => element.props['data-mcp-tool']) }
}

test('dozens of tools are paged; searching names, titles and full descriptions resets to the first matching page', async t => {
  const ctx = mount(t, Array.from({ length: 53 }, (_, index) => tool(index, index === 51 ? { title: '查询账单', description: 'Invoice search matches the unabridged description' } : {})))
  assert.equal(ctx.names().length, 20)
  await ctx.panel.click('下一页工具')
  assert.equal(ctx.names()[0], 'tool_20')
  await ctx.panel.click('下一页工具')
  assert.equal(ctx.names().length, 13)
  assert.ok(ctx.panel.button('下一页工具').props.disabled)
  ctx.change('搜索 MCP 工具', ' INVOICE ')
  assert.deepEqual(ctx.names(), ['tool_51'])
  ctx.change('搜索 MCP 工具', '账单')
  assert.deepEqual(ctx.names(), ['tool_51'])
  ctx.change('搜索 MCP 工具', 'tool_52')
  assert.deepEqual(ctx.names(), ['tool_52'])
  assert.equal(ctx.changes.length, 0, 'Browsing must not grant tools or write configuration')
})

test('selection survives search and pagination; editing a filtered row changes its name rather than its list index', async t => {
  const ctx = mount(t)
  ctx.change('搜索 MCP 工具', 'tool_42')
  ctx.field('启用工具 tool_42').props.onChange({ target: { checked: true } }); ctx.panel.render()
  assert.equal(ctx.field('搜索 MCP 工具').props.value, 'tool_42')
  assert.deepEqual(ctx.changes.map(change => change.name), ['tool_42'])
  await ctx.panel.click('清空工具搜索')
  ctx.change('筛选 MCP 工具', 'enabled')
  assert.deepEqual(ctx.names(), ['tool_42'])
  assert.equal(ctx.field('启用工具 tool_42').props.checked, true)
  ctx.field('启用工具 tool_42').props.onChange({ target: { checked: false } }); ctx.panel.render()
  assert.ok(ctx.panel.text().includes('没有匹配的工具'))
  await ctx.panel.click('显示全部工具')
  assert.equal(ctx.names().length, 20)
  assert.match(ctx.panel.text(), /已选\s+0\s+项/)
})

test('an empty search has a recovery action and the review filter preserves explicit reapproval', async t => {
  const ctx = mount(t, [tool(1), tool(2, { needs_review: true })])
  ctx.change('搜索 MCP 工具', 'no-such-tool')
  assert.equal(ctx.names().length, 0)
  assert.ok(ctx.panel.text().includes('试试其它名称或描述'))
  await ctx.panel.click('显示全部工具')
  ctx.change('筛选 MCP 工具', 'review')
  assert.deepEqual(ctx.names(), ['tool_02'])
  assert.equal(ctx.field('启用工具 tool_02').props.checked, false)
  assert.equal(ctx.changes.length, 0)
})

test('details expose complete text, required/type/default/enum parameters and original input/output definitions', async t => {
  const schema = { type: 'object', required: ['query'], properties: {
    query: { type: 'string', description: '完整参数说明' },
    count: { type: ['integer', 'null'], default: 0, enum: [0, 1, 2] },
    options: { $ref: '#/$defs/Options' },
    mode: { oneOf: [{ type: 'string' }, { type: 'boolean' }] },
  } }
  const description = 'Full description\n<img src=x onerror=alert(1)>\nEnd of description'
  const ctx = mount(t, [tool(1, { description, inputSchema: schema, outputSchema: { type: 'string' } })])
  await ctx.panel.click('查看工具 tool_01 详情')
  assert.equal(ctx.panel.button('查看工具 tool_01 详情').props['aria-expanded'], true)
  assert.ok(ctx.panel.text().includes(description))
  const tab = name => ctx.panel.elements().find(element => element.props.role === 'tab' && ctx.panel.text(element) === name)
  tab('参数').props.onClick(); ctx.panel.render()
  assert.ok(ctx.panel.text().includes('完整参数说明') && ctx.panel.text().includes('必填') && ctx.panel.text().includes('integer | null'))
  assert.ok(ctx.panel.text().includes('默认值：') && ctx.panel.text().includes('[0,1,2]') && ctx.panel.text().includes('#/$defs/Options') && ctx.panel.text().includes('组合类型'))
  tab('完整定义').props.onClick(); ctx.panel.render()
  assert.equal(ctx.panel.elements().find(element => element.type === 'pre').props.children, JSON.stringify(schema, null, 2))
  assert.ok(ctx.panel.text().includes('输出定义'))
  assert.ok(!ctx.panel.elements().some(element => element.type === 'img' || element.props.dangerouslySetInnerHTML))
  assert.equal(ctx.changes.length, 0)
})

test('details keyboard navigation and policy edits preserve focus targets and enforce approval for writes', async t => {
  const ctx = mount(t, [tool(1)])
  await ctx.panel.click('查看工具 tool_01 详情')
  const first = ctx.panel.elements().find(element => element.props.role === 'tab' && element.props['aria-selected'])
  let prevented = false, focused = -1
  first.props.onKeyDown({ key: 'End', preventDefault() { prevented = true }, currentTarget: { parentElement: { querySelectorAll: () => [{ focus() { focused = 0 } }, {}, { focus() { focused = 2 } }] } } }); ctx.panel.render()
  assert.ok(prevented)
  assert.equal(focused, 2)
  assert.equal(ctx.panel.elements().find(element => element.props.role === 'tab' && element.props['aria-selected']).props.children, '完整定义')
  assert.ok(ctx.field('tool_01 逐次确认').props.disabled && ctx.field('tool_01 逐次确认').props.checked)
  ctx.change('tool_01 风险级别', 'read')
  assert.equal(ctx.panel.button('查看工具 tool_01 详情').props['aria-expanded'], true, 'Policy edits must not close details')
  assert.ok(!ctx.field('tool_01 逐次确认').props.disabled)
  ctx.field('tool_01 逐次确认').props.onChange({ target: { checked: false } }); ctx.panel.render()
  ctx.change('tool_01 风险级别', 'destructive')
  assert.ok(ctx.field('tool_01 逐次确认').props.disabled && ctx.field('tool_01 逐次确认').props.checked)
  assert.equal(ctx.changes.at(-1).change.require_approval, true)
})

test('stale or read-only catalogs still allow inspection but reject every permission change', async t => {
  const ctx = mount(t, [tool(1, { policy: { risk: 'read', enabled: true, require_approval: false } })], { disabled: true })
  assert.ok(ctx.field('启用工具 tool_01').props.disabled)
  ctx.field('启用工具 tool_01').props.onChange({ target: { checked: false } })
  await ctx.panel.click('查看工具 tool_01 详情')
  assert.ok(ctx.field('tool_01 风险级别').props.disabled && ctx.field('tool_01 逐次确认').props.disabled)
  ctx.change('tool_01 风险级别', 'write')
  ctx.field('tool_01 逐次确认').props.onChange({ target: { checked: true } })
  assert.equal(ctx.changes.length, 0)
})

test('catalog replacement clamps a removed page; schema changes close stale details without granting new tools', async t => {
  const ctx = mount(t)
  await ctx.panel.click('下一页工具'); await ctx.panel.click('下一页工具')
  ctx.panel.rerender({ tools: [tool(1), tool(2)] })
  assert.deepEqual(ctx.names(), ['tool_01', 'tool_02'])
  await ctx.panel.click('查看工具 tool_01 详情')
  ctx.panel.rerender({ tools: [tool(1, { schema_digest: 'changed' })] })
  assert.equal(ctx.panel.button('查看工具 tool_01 详情').props['aria-expanded'], false)
  assert.equal(ctx.field('启用工具 tool_01').props.checked, false)
})

test('unusual schemas and empty capabilities are honest and remain inspectable', async t => {
  const ctx = mount(t, [tool(1, { inputSchema: { $ref: '#/$defs/Request' } })])
  await ctx.panel.click('查看工具 tool_01 详情')
  ctx.panel.elements().find(element => element.props.role === 'tab' && ctx.panel.text(element) === '参数').props.onClick(); ctx.panel.render()
  assert.ok(ctx.panel.text().includes('引用、组合类型或其它约束'))
  for (const schema of [null, false, [], { properties: null }, { properties: { a: true, b: null } }]) assert.doesNotThrow(() => ctx.panel.moduleExports.schemaParameters(schema))
  ctx.panel.rerender({ tools: [], hasOtherCapabilities: true })
  assert.ok(ctx.panel.text().includes('它提供了资源或提示'))
  assert.ok(!ctx.field('搜索 MCP 工具'))
})

test('batch filter actions enable or disable only matching filtered tools safely', async t => {
  const ctx = mount(t, [tool(1), tool(2, { description: 'alpha lookup' }), tool(3, { description: 'alpha search' })])
  ctx.change('搜索 MCP 工具', 'alpha')
  await ctx.panel.click('全选当前筛选')
  const enabledNames = ctx.changes.filter(item => item.change.enabled).map(item => item.name)
  assert.deepEqual(enabledNames, ['tool_02', 'tool_03'])
  await ctx.panel.click('取消当前筛选')
  const disabledNames = ctx.changes.filter(item => item.change.enabled === false).map(item => item.name)
  assert.deepEqual(disabledNames, ['tool_02', 'tool_03'])
})
