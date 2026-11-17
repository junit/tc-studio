import { LanguageDescription, LanguageSupport, StreamLanguage } from '@codemirror/language'
import { javascript } from '@codemirror/lang-javascript'
import { json } from '@codemirror/lang-json'
import { markdown, markdownLanguage } from '@codemirror/lang-markdown'
import { yaml, yamlFrontmatter } from '@codemirror/lang-yaml'
import type { Extension } from '@codemirror/state'

const languageDescriptions = [
  LanguageDescription.of({
    name: 'JavaScript',
    alias: ['javascript', 'js', 'jsx', 'mjs', 'cjs'],
    extensions: ['js', 'jsx', 'mjs', 'cjs'],
    support: javascript({ jsx: true }),
  }),
  LanguageDescription.of({
    name: 'TypeScript',
    alias: ['typescript', 'ts', 'tsx'],
    extensions: ['ts', 'tsx'],
    support: javascript({ typescript: true, jsx: true }),
  }),
  LanguageDescription.of({
    name: 'Python',
    alias: ['python', 'py'],
    extensions: ['py', 'pyw'],
    load: async () => (await import('@codemirror/lang-python')).python(),
  }),
  LanguageDescription.of({
    name: 'JSON',
    alias: ['json'],
    extensions: ['json'],
    support: json(),
  }),
  LanguageDescription.of({
    name: 'YAML',
    alias: ['yaml', 'yml'],
    extensions: ['yaml', 'yml'],
    support: yaml(),
  }),
  LanguageDescription.of({
    name: 'Shell',
    alias: ['shell', 'bash', 'sh', 'zsh'],
    extensions: ['sh', 'bash', 'zsh'],
    load: async () => {
      const { shell } = await import('@codemirror/legacy-modes/mode/shell')
      return new LanguageSupport(StreamLanguage.define(shell))
    },
  }),
] as const

const skillMarkdown = yamlFrontmatter({
  content: markdown({ base: markdownLanguage, codeLanguages: languageDescriptions }),
})

/** Parsers are loaded from our own build; viewing a skill never executes its code. */
export async function editorLanguage(filename: string): Promise<Extension> {
  if (/\.(md|markdown)$/i.test(filename)) return skillMarkdown
  const description = LanguageDescription.matchFilename(languageDescriptions, filename)
  return description ? description.load() : []
}
