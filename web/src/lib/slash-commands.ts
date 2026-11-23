export interface SlashCommand {
  id: string
  kind: 'skill' | 'mcp_prompt'
  asset_id: string
  name: string
  description: string
  token: string
  version: string
  prompt_name?: string
  arguments: Array<{ name: string; description?: string; required?: boolean }>
}

export interface CommandInvocation {
  id: string
  version: string
  arguments: Record<string, string>
}

export type ResolvedCommand = Omit<SlashCommand, 'arguments'> & { arguments: Record<string, string> }

export function selectedCommand(text: string, catalog: SlashCommand[]): SlashCommand | undefined {
  const token = text.trimStart().split(/\s/, 1)[0]
  return catalog.find(command => command.token === token)
}

export function commandQuery(text: string): string | null {
  const trimmed = text.trimStart()
  return /^\/[^\s/]*$/.test(trimmed) ? trimmed.slice(1).toLowerCase() : null
}

export function filterCommands(catalog: SlashCommand[], query: string): SlashCommand[] {
  const keyword = query.toLowerCase()
  return catalog.filter(command => [command.token.slice(1), command.name, command.description]
    .some(value => value.toLowerCase().includes(keyword)))
}

export function insertCommand(text: string, command: SlashCommand): string {
  return text.trimStart().replace(/^\S*/, command.token).replace(/\s*$/, '') + ' '
}

export function commandInvocation(command: SlashCommand, values: Record<string, string>, text = ''): CommandInvocation {
  const tail = text.trimStart().slice(command.token.length).trim()
  if (command.kind === 'mcp_prompt' && tail.startsWith('{')) {
    let parsed: unknown
    try { parsed = JSON.parse(tail) } catch { throw new Error('MCP 提示参数必须是 JSON 对象，或通过命令参数表单填写') }
    if (!parsed || Array.isArray(parsed) || typeof parsed !== 'object'
      || Object.entries(parsed).some(([name, value]) => !command.arguments.some(field => field.name === name) || typeof value !== 'string')) {
      throw new Error('MCP 提示仅接受已声明的字符串参数')
    }
    values = parsed as Record<string, string>
  }
  const args: Record<string, string> = {}
  for (const field of command.arguments) {
    const value = Object.prototype.hasOwnProperty.call(values, field.name) ? values[field.name] : undefined
    if (field.required && !value?.trim()) throw new Error(`请填写 MCP 提示必填参数：${field.name}`)
    if (value !== undefined && (value !== '' || field.required)) args[field.name] = value
  }
  return { id: command.id, version: command.version, arguments: args }
}
