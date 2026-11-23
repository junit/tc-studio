import assert from 'node:assert/strict'
import { test } from 'node:test'
import { compileComponent, mountComponent } from './test-mcp-observation.mjs'

const compiled = await compileComponent('SlashCommandMenu')
const skill = { id: 'skill:1', kind: 'skill', token: '/grilling', name: 'grilling', description: '逐轮讨论方案', version: 'fixed-version', arguments: [] }
const prompt = { ...skill, id: 'mcp_prompt:2:review', kind: 'mcp_prompt', token: '/mcp:Review:review', name: 'Review / review',
  arguments: [{ name: 'topic', description: '审查主题', required: true }, { name: 'format' }] }

test('slash menu reports loading, empty and failure states and selects a stable command', async t => {
  const selected = [], hovered = []
  const host = mountComponent(t, compiled, 'SlashCommandMenu', { commands: [], selectedIndex: 0, loading: true, error: '', onSelect: value => selected.push(value), onHover: value => hovered.push(value) })
  assert.match(host.text(), /正在读取/)
  host.rerender({ loading: false })
  assert.match(host.text(), /没有匹配命令/)
  host.rerender({ error: '无法读取命令列表' })
  assert.match(host.text(), /无法读取命令列表/)
  host.rerender({ error: '', commands: [skill, prompt], selectedIndex: 1 })
  const options = host.elements().filter(element => element.props.role === 'option')
  assert.equal(options.length, 2)
  assert.equal(options[1].props['aria-selected'], true)
  options[0].props.onMouseEnter()
  let prevented = false
  options[0].props.onMouseDown({ preventDefault() { prevented = true } })
  options[1].props.onClick()
  assert.equal(prevented, true)
  assert.deepEqual(hovered, [0])
  assert.deepEqual(selected, [prompt])
})

test('selected command shows its version and declared MCP fields with cancellation', async t => {
  const changed = [], removed = []
  const host = mountComponent(t, compiled, 'SlashCommandSelection', { command: prompt, values: { topic: 'rate limits' },
    onChange: (...args) => changed.push(args), onRemove: () => removed.push(true) })
  assert.match(host.text(), /fixed-ve/)
  const inputs = host.elements().filter(element => element.type === 'input')
  assert.equal(inputs.length, 2)
  assert.equal(inputs[0].props.value, 'rate limits')
  assert.equal(inputs[0].props.required, true)
  inputs[0].props.onChange({ target: { value: 'design' } })
  assert.deepEqual(changed, [['topic', 'design']])
  await host.click('取消命令')
  assert.deepEqual(removed, [true])
  host.rerender({ command: skill, values: {} })
  assert.equal(host.elements().filter(element => element.type === 'input').length, 0)
})
