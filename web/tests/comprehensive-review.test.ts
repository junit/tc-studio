import assert from 'node:assert/strict'
import { readFile } from 'node:fs/promises'
import { test } from 'node:test'
import { Marked, marked } from 'marked'
import hljs from 'highlight.js'
import bash from 'highlight.js/lib/languages/bash'
import css from 'highlight.js/lib/languages/css'
import javascript from 'highlight.js/lib/languages/javascript'
import json from 'highlight.js/lib/languages/json'
import markdown from 'highlight.js/lib/languages/markdown'
import python from 'highlight.js/lib/languages/python'
import sql from 'highlight.js/lib/languages/sql'
import typescript from 'highlight.js/lib/languages/typescript'
import xml from 'highlight.js/lib/languages/xml'
import yaml from 'highlight.js/lib/languages/yaml'
import { compileComponent } from '../scripts/test-mcp-observation.mjs'
import { commandInvocation, type SlashCommand } from '../src/lib/slash-commands.ts'

test('commandInvocation ignores Object.prototype properties for declared parameter names', () => {
  const command: SlashCommand = {
    id: 'mcp_prompt:conn:p1',
    kind: 'mcp_prompt',
    asset_id: 'conn',
    name: 'Conn / p1',
    description: 'test',
    token: '/mcp:Conn:p1',
    version: 'v1',
    prompt_name: 'p1',
    arguments: [{ name: 'toString', required: true }],
  }
  assert.throws(() => commandInvocation(command, {}), /请填写 MCP 提示必填参数：toString/)
  const ok = commandInvocation(command, { toString: 'hello' })
  assert.deepEqual(ok.arguments, { toString: 'hello' })
})

test('MarkdownView blocks protocol-relative slash/backslash hrefs at render time', async () => {
  const script = await compileComponent('../../common/MarkdownView')
  const jsx = (type: unknown, props: Record<string, unknown> | null, key?: unknown) => ({ type, props: props || {}, key })
  const react = {
    useState: (initial: unknown) => [typeof initial === 'function' ? (initial as () => unknown)() : initial, () => {}],
    useRef: (initial: unknown) => ({ current: initial }),
    useMemo: (factory: () => unknown) => factory(),
    useEffect: () => {},
  }
  const modules: Record<string, unknown> = {
    react: { default: react, ...react },
    'react/jsx-runtime': { jsx, jsxs: jsx, Fragment: 'Fragment' },
    marked: { Marked, marked },
    'highlight.js/lib/core': { default: hljs },
    ...Object.fromEntries(
      Object.entries({ bash, css, javascript, json, markdown, python, sql, typescript, xml, yaml })
        .map(([name, definition]) => [`highlight.js/lib/languages/${name}`, { default: definition }])
    ),
    'highlight.js/styles/atom-one-dark.css': {},
    'lucide-react': new Proxy({}, { get: (_t, name) => String(name) }),
    '@/components/agent/EChartsViewer': { EChartsViewer: 'EChartsViewer' },
    '@/lib/auth': { fetchAuthenticatedBlob: async () => new Blob() },
  }
  const mod = { exports: {} as Record<string, (...args: unknown[]) => unknown> }
  script.runInNewContext({
    module: mod,
    exports: mod.exports,
    require: (id: string) => {
      if (!(id in modules)) throw new Error(`unexpected module: ${id}`)
      return modules[id]
    },
    URL,
    Blob,
    document: { createElement: () => ({}) },
    window: {},
    console,
  })
  const MarkdownView = mod.exports.MarkdownView
  const tree = MarkdownView({
    content: '[p1](/\\attacker.example/x) [p2](//attacker.example/x) [ok](/api/agent/bots/b1/files/a.txt) [web](https://example.com)',
  }) as { props?: { children?: unknown } }
  const serialized = JSON.stringify(tree)
  assert.ok(!serialized.includes('attacker.example/x'), 'protocol-relative slash/backslash URL must not survive in rendered href')
  assert.ok(serialized.includes('/api/agent/bots/b1/files/a.txt'))
  assert.ok(serialized.includes('https://example.com'))
})

test('AgentTopologyViewer guards self-loop geometry and modal fetch lifecycle', async () => {
  const source = await readFile(new URL('../src/components/agent/AgentTopologyViewer.tsx', import.meta.url), 'utf8')
  assert.ok(source.includes("mode === 'full' || (mode === 'modal' && isOpen)"))
  assert.ok(source.includes('dist < 1e-6'))
})

test('AgentMessageCards treats self-healed code parsing retries as non-fatal and detects legacy English text', async () => {
  const script = await compileComponent('AgentMessageCards')
  const jsx = (type: unknown, props: Record<string, unknown> | null, key?: unknown) => ({ type, props: props || {}, key })
  const react = {
    useState: (initial: unknown) => [typeof initial === 'function' ? (initial as () => unknown)() : initial, () => {}],
    useMemo: (factory: () => unknown) => factory(),
    useEffect: () => {},
  }
  const modules: Record<string, unknown> = {
    react: { default: react, ...react },
    'react/jsx-runtime': { jsx, jsxs: jsx, Fragment: 'Fragment' },
    'lucide-react': new Proxy({}, { get: (_t, name) => String(name) }),
    '@/components/common/MarkdownView': { MarkdownView: 'MarkdownView' },
    '@/components/agent/AgentTopologyViewer': { AgentTopologyViewer: 'AgentTopologyViewer' },
  }
  const mod = { exports: {} as Record<string, (...args: unknown[]) => any> }
  script.runInNewContext({
    module: mod,
    exports: mod.exports,
    require: (id: string) => {
      if (!(id in modules)) throw new Error(`unexpected module: ${id}`)
      return modules[id]
    },
    console,
  })
  const { parseExecutionOutput, buildAgentRunFromMessage } = mod.exports

  const legacyRaw = 'Error in code parsing:\nYour code snippet is invalid, because the regex pattern <code>(.*?)</code> was not found in it.\n你好！'
  const parsedLegacy = parseExecutionOutput(legacyRaw)
  assert.equal(parsedLegacy.isFormatRetry, true)
  assert.equal(parsedLegacy.isError, false)

  const friendlyRaw = '> ℹ️ **模型输出格式纠错重试**\n\n模型本步未按 `<code>` 代码块格式输出，系统已自动提示模型修正格式并重试。'
  const parsedFriendly = parseExecutionOutput(friendlyRaw)
  assert.equal(parsedFriendly.isFormatRetry, true)
  assert.equal(parsedFriendly.isError, false)

  const recoveredRun = buildAgentRunFromMessage({
    isStreaming: false,
    executionLogs: [{ step: 1, output: friendlyRaw, status: 'error', kind: 'format_retry' }],
    codeBlocks: [{ step: 2, code: 'final_answer("你好！")', status: 'success' }],
  })
  assert.equal(recoveredRun.status, 'completed')
  assert.equal(recoveredRun.steps[0].kind, 'format_retry')
  assert.equal(recoveredRun.steps[0].title, '输出格式纠错重试')

  const failedRun = buildAgentRunFromMessage({
    isStreaming: false,
    executionLogs: [{ step: 1, output: friendlyRaw, status: 'error', kind: 'format_retry' }],
  })
  assert.equal(failedRun.status, 'failed')
})
