import test from 'node:test'
import assert from 'node:assert/strict'
import { EditorState } from '@codemirror/state'
import { syntaxTree } from '@codemirror/language'
import { editorLanguage } from '../src/lib/editor-languages.ts'

test('skill Markdown parses frontmatter separately from headings and lists', async () => {
  const state = EditorState.create({
    doc: '---\nname: report\ndescription: 中文报告\n---\n\n# Instructions\n\n- first\n- second\n',
    extensions: [await editorLanguage('SKILL.md')],
  })
  const tree = syntaxTree(state).toString()
  assert.match(tree, /Frontmatter/)
  assert.match(tree, /ATXHeading1/)
  assert.match(tree, /BulletList/)
  assert.equal(state.doc.toString().includes('description: 中文报告'), true, 'Parsing must preserve exact source')
})

test('package code loads language parsers without executing Python or JavaScript', async () => {
  const fixtures = [
    ['scripts/run.py', 'def execute(value=1):\n    return value + 1\n', /FunctionDefinition/],
    ['scripts/check.ts', 'const value: number = 1;\n', /VariableDeclaration/],
    ['config.json', '{"value": 1}', /Object/],
    ['config.yaml', 'name: report\n', /Mapping/],
    ['scripts/check.sh', 'printf "%s\\n" "$VALUE"\n', /variableName/],
  ] as const
  for (const [filename, doc, expected] of fixtures) {
    const state = EditorState.create({ doc, extensions: [await editorLanguage(filename)] })
    assert.match(syntaxTree(state).toString(), expected, filename)
    assert.equal(state.doc.toString(), doc)
  }
})

test('unknown source formats retain exact active markup as inert plain text', async () => {
  const doc = '<svg onload="window.__packageAttack=true"></svg>'
  const state = EditorState.create({ doc, extensions: [await editorLanguage('asset.unknown')] })
  assert.equal(state.doc.toString(), doc)
  assert.equal(syntaxTree(state).length, 0)
})
