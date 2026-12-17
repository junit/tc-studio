export type AccessLevel = 'read' | 'write' | 'high_risk'

const READ_VERBS = new Set([
  'describe',
  'get',
  'query',
  'search',
  'check',
  'fetch',
  'pull',
  'list',
])

const WRITE_VERBS = new Set([
  'create',
  'add',
  'modify',
  'update',
  'set',
  'send',
  'push',
  'import',
  'batch',
  'delete',
  'del',
  'destroy',
  'remove',
  'clear',
  'clean',
  'drop',
  'forbid',
  'ban',
  'unban',
  'kick',
  'recall',
  'withdraw',
  'close',
  'stop',
  'start',
  'restart',
  'resume',
  'cancel',
  'enable',
  'disable',
  'switch',
  'copy',
  'insert',
  'release',
  'bind',
  'unbind',
  'pin',
  'unpin',
  'mark',
  'change',
  'authenticate',
  'generate',
  'translate',
  'speech',
  'top',
  'multiaccount',
  'setnospeaking',
  'allow',
])

/**
 * Tokenize an API action/command path consistently with backend `core/agent/risk.py`.
 * Splits on `/`, `_`, `-`, `.`, whitespace, and camelCase transitions.
 */
export function tokenizeActionName(raw: string): string[] {
  const spaced = String(raw || '')
    .replace(/([a-z0-9])([A-Z])/g, '$1 $2')
    .replace(/[/_.\-\s]+/g, ' ')
    .trim()
    .toLowerCase()
  return spaced ? spaced.split(/\s+/) : []
}

/**
 * Infer API access level matching backend `core/cloud_policy.py`.
 * Explicit preview result from the backend always takes precedence.
 */
export function inferApiAccessLevel(
  api: {
    api_id?: string
    action?: string
    command?: string
    is_high_risk?: boolean
  },
  previewAccessLevel?: AccessLevel,
): AccessLevel {
  if (previewAccessLevel) return previewAccessLevel
  if (api.is_high_risk) return 'high_risk'

  const target = api.action || api.command || api.api_id || ''
  const leaf = target.includes('/') ? target.slice(target.lastIndexOf('/') + 1) : target
  const leafTokens = tokenizeActionName(leaf)
  const tokens = tokenizeActionName(target)
  if (tokens.length === 0) return 'write'

  const head = leafTokens[0] || tokens[0]
  if (head && (READ_VERBS.has(head) || head.startsWith('get'))) return 'read'
  if (
    !tokens.some((t) => WRITE_VERBS.has(t)) &&
    tokens.some((t) => READ_VERBS.has(t) || t.startsWith('get'))
  ) {
    return 'read'
  }
  return 'write'
}
