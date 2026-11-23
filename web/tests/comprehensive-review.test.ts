import assert from 'node:assert/strict'
import { readFile } from 'node:fs/promises'
import { test } from 'node:test'
import { Marked, marked } from 'marked'
import hljs from 'highlight.js'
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
    'highlight.js': { default: hljs },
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
