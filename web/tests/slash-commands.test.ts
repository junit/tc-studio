import assert from 'node:assert/strict'
import { test } from 'node:test'
import { commandInvocation, commandQuery, filterCommands, insertCommand, selectedCommand } from '../src/lib/slash-commands.ts'
import type { SlashCommand } from '../src/lib/slash-commands.ts'

const skill: SlashCommand = { id: 'skill:1', kind: 'skill', asset_id: '1', name: 'grilling', description: '逐轮拷问方案', token: '/grilling', version: 'version-1', arguments: [] }
const prompt: SlashCommand = { id: 'mcp_prompt:2:review', kind: 'mcp_prompt', asset_id: '2', name: 'Review / review', description: 'Review topic', token: '/mcp:Review:review', version: 'digest-1', arguments: [{ name: 'topic', required: true }, { name: 'format' }] }

test('completion only opens for a leading command token, preserving paths, URLs and body text', () => {
  assert.equal(commandQuery('/'), '')
  assert.equal(commandQuery('  /gri'), 'gri')
  for (const input of ['/grilling task', '/Users/example/file.py', 'https://example.test/a', 'text /grilling']) assert.equal(commandQuery(input), null)
  assert.deepEqual(filterCommands([skill, prompt], '拷问'), [skill])
  assert.deepEqual(filterCommands([skill, prompt], 'mcp:review'), [prompt])
})

test('selection uses exact tokens and emits stable IDs and versions rather than rewriting the request', () => {
  assert.equal(selectedCommand('/grilling task', [skill, prompt]), skill)
  assert.equal(selectedCommand('/gri task', [skill, prompt]), undefined)
  assert.equal(insertCommand('/gri', skill), '/grilling ')
  assert.equal(insertCommand('/gri existing task', skill), '/grilling existing task ')
  assert.deepEqual(commandInvocation(skill, {}), { id: 'skill:1', version: 'version-1', arguments: {} })
})

test('MCP parameter form requires declared fields and never forwards stale values from another command', () => {
  assert.throws(() => commandInvocation(prompt, {}), /topic/)
  assert.deepEqual(commandInvocation(prompt, { topic: 'rate limits', unrelated: 'stale', format: '' }), {
    id: prompt.id, version: prompt.version, arguments: { topic: 'rate limits' },
  })
})

test('MCP raw JSON uses the same declared string parameter contract as the form', () => {
  assert.deepEqual(commandInvocation(prompt, {}, '/mcp:Review:review {"topic":"design"}').arguments, { topic: 'design' })
  assert.throws(() => commandInvocation(prompt, {}, '/mcp:Review:review {"topic":3}'), /字符串参数/)
  assert.throws(() => commandInvocation(prompt, {}, '/mcp:Review:review {"topic":"x","unknown":"x"}'), /字符串参数/)
  assert.throws(() => commandInvocation(prompt, {}, '/mcp:Review:review {broken}'), /JSON/)
})
