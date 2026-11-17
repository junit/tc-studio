import { useEffect, useId, useRef, useState } from 'react'
import { Button } from '@/components/ui/button'

export type McpInputAction = 'accept' | 'decline' | 'cancel'
export type McpInputState = 'waiting' | 'answered' | 'accepted' | 'declined' | 'cancelled' | 'expired'
export interface McpInputRequest {
  id: string
  run_id: string
  bot_id?: string
  asset_id: string
  asset_name: string
  message: string
  mode: 'form' | 'url' | 'roots' | 'sampling' | 'sampling-result'
  schema?: object
  url?: string
  details?: Record<string, unknown>
  /** Unix timestamp, in seconds. */
  expires_at: number
  state: McpInputState
}

export type McpInputChoice = { value: string; title: string }
export type McpInputStringFormat = 'date' | 'date-time' | 'email' | 'uri'
type FieldBase = { name: string; title: string; description?: string; required: boolean }
export type McpInputField = FieldBase & (
  | { type: 'string'; choices?: McpInputChoice[]; minLength?: number; maxLength?: number; format?: McpInputStringFormat }
  | { type: 'number' | 'integer'; minimum?: number; maximum?: number }
  | { type: 'boolean' }
  | { type: 'array'; choices: McpInputChoice[]; minItems?: number; maxItems?: number }
)
export interface McpInputCardProps {
  request: McpInputRequest
  onRespond: (id: string, action: McpInputAction, content?: Record<string, unknown>) => Promise<void>
}

type RawValue = string | boolean | string[] | undefined
type Values = Record<string, RawValue>
const MAX_CONTENT_BYTES = 8 * 1024
const formatHints: Record<McpInputStringFormat, string> = {
  date: '日期，例如 2026-11-13',
  'date-time': '日期时间，含时区，例如 2026-11-13T09:30:00+08:00',
  email: '电子邮箱，例如 name@example.com',
  uri: '完整地址，例如 https://example.com/path',
}
const inputClass = 'w-full min-w-0 rounded-md border border-slate-300 bg-white px-3 py-2 text-sm text-slate-900 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-blue-500 disabled:opacity-60 dark:border-slate-700 dark:bg-slate-950 dark:text-slate-100'
const stateLabels: Record<McpInputState, string> = {
  waiting: '等待回复', answered: '已发送', accepted: '已确认', declined: '已拒绝', cancelled: '已取消', expired: '请求已过期',
}

function object(value: unknown): value is Record<string, unknown> {
  return value !== null && typeof value === 'object' && !Array.isArray(value)
}
function allowed(value: Record<string, unknown>, keys: string[]) {
  if (Object.keys(value).some(key => !keys.includes(key))) throw new Error('unsupported_schema')
}
function text(value: unknown): string | undefined {
  if (value === undefined) return undefined
  if (typeof value !== 'string') throw new Error('unsupported_schema')
  return value
}
function bound(value: unknown, integer = false): number | undefined {
  if (value === undefined) return undefined
  if (typeof value !== 'number' || !Number.isFinite(value) || integer && (!Number.isSafeInteger(value) || value < 0)) throw new Error('unsupported_schema')
  return value
}
function choices(value: Record<string, unknown>): McpInputChoice[] | undefined {
  let titles: string[] | undefined
  if (value.enumNames !== undefined) {
    if (!Array.isArray(value.enum) || !Array.isArray(value.enumNames) || value.enumNames.length !== value.enum.length
      || value.enumNames.some(title => typeof title !== 'string')) throw new Error('unsupported_schema')
    titles = value.enumNames as string[]
  }
  if (value.enum === undefined && value.oneOf === undefined) return undefined
  if (value.enum !== undefined && value.oneOf !== undefined) throw new Error('unsupported_schema')
  const items = value.enum ?? value.oneOf
  if (!Array.isArray(items) || items.length === 0) throw new Error('unsupported_schema')
  const result = items.map((item, index) => {
    if (value.enum !== undefined) {
      if (typeof item !== 'string') throw new Error('unsupported_schema')
      return { value: item, title: titles?.[index] ?? item }
    }
    if (!object(item) || typeof item.const !== 'string') throw new Error('unsupported_schema')
    allowed(item, ['const', 'title'])
    return { value: item.const, title: text(item.title) ?? item.const }
  })
  if (new Set(result.map(item => item.value)).size !== result.length) throw new Error('unsupported_schema')
  return result
}

function fields(schema: unknown): McpInputField[] {
  if (!object(schema) || schema.type !== 'object') throw new Error('unsupported_schema')
  allowed(schema, ['type', 'properties', 'required', 'title', 'description', 'additionalProperties', '$schema'])
  text(schema.title); text(schema.description); text(schema.$schema)
  if (schema.additionalProperties !== undefined && typeof schema.additionalProperties !== 'boolean') throw new Error('unsupported_schema')
  const properties = schema.properties ?? {}
  const required = schema.required ?? []
  if (!object(properties) || Object.keys(properties).length > 12 || !Array.isArray(required)
    || required.some(name => typeof name !== 'string' || !Object.prototype.hasOwnProperty.call(properties, name))
    || new Set(required).size !== required.length) throw new Error('unsupported_schema')
  return Object.entries(properties).map(([name, raw]): McpInputField => {
    if (!object(raw)) throw new Error('unsupported_schema')
    const base: FieldBase = { name, title: text(raw.title) || name, description: text(raw.description), required: required.includes(name) }
    const common = ['type', 'title', 'description', 'default']
    switch (raw.type) {
      case 'string': {
        allowed(raw, [...common, 'enum', 'oneOf', 'enumNames', 'minLength', 'maxLength', 'format'])
        const minLength = bound(raw.minLength, true), maxLength = bound(raw.maxLength, true)
        if (minLength !== undefined && maxLength !== undefined && minLength > maxLength) throw new Error('unsupported_schema')
        const format = text(raw.format) as McpInputStringFormat | undefined
        if (format !== undefined && !Object.prototype.hasOwnProperty.call(formatHints, format)) throw new Error('unsupported_schema')
        return { ...base, type: 'string', choices: choices(raw), minLength, maxLength, format }
      }
      case 'number':
      case 'integer': {
        allowed(raw, [...common, 'minimum', 'maximum'])
        const minimum = bound(raw.minimum), maximum = bound(raw.maximum)
        if (minimum !== undefined && maximum !== undefined && minimum > maximum) throw new Error('unsupported_schema')
        return { ...base, type: raw.type, minimum, maximum }
      }
      case 'boolean':
        allowed(raw, common)
        return { ...base, type: 'boolean' }
      case 'array': {
        allowed(raw, [...common, 'items', 'minItems', 'maxItems', 'uniqueItems'])
        if (!object(raw.items) || raw.items.type !== 'string' || raw.items.enum === undefined
          || raw.uniqueItems !== undefined && typeof raw.uniqueItems !== 'boolean') throw new Error('unsupported_schema')
        allowed(raw.items, ['type', 'enum', 'title', 'description'])
        text(raw.items.title); text(raw.items.description)
        const minItems = bound(raw.minItems, true), maxItems = bound(raw.maxItems, true)
        if (minItems !== undefined && maxItems !== undefined && minItems > maxItems) throw new Error('unsupported_schema')
        return { ...base, type: 'array', choices: choices(raw.items)!, minItems, maxItems }
      }
      default: throw new Error('unsupported_schema')
    }
  })
}

function contentFor(specification: McpInputField[], values: Values): Record<string, unknown> {
  const entries: [string, unknown][] = []
  for (const field of specification) {
    let raw = Object.prototype.hasOwnProperty.call(values, field.name) ? values[field.name] : undefined
    // A required array must be present; its empty selection is valid unless minItems forbids it.
    if (raw === undefined && field.type === 'array' && field.required) raw = []
    const empty = raw === undefined || field.type !== 'boolean' && (
      Array.isArray(raw) ? raw.length === 0 && !field.required
        : typeof raw === 'string' && (field.type === 'string' ? !field.choices && raw === '' : raw.trim() === '')
    )
    if (empty) {
      if (field.required) throw new Error(`请填写“${field.title}”`)
      continue
    }
    let value: unknown = raw
    if (field.type === 'string') {
      if (typeof raw !== 'string') throw new Error(`请填写“${field.title}”`)
      const length = Array.from(raw).length
      if (field.minLength !== undefined && length < field.minLength) throw new Error(`“${field.title}”至少需要 ${field.minLength} 个字符`)
      if (field.maxLength !== undefined && length > field.maxLength) throw new Error(`“${field.title}”最多允许 ${field.maxLength} 个字符`)
      if (field.choices && !field.choices.some(option => option.value === raw)) throw new Error(`请重新选择“${field.title}”`)
    } else if (field.type === 'number' || field.type === 'integer') {
      if (typeof raw !== 'string' || !/^[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?$/.test(raw.trim())) throw new Error(`“${field.title}”需要填写有效数字`)
      const number = Number(raw.trim())
      if (!Number.isFinite(number) || field.type === 'integer' && !Number.isSafeInteger(number)) throw new Error(`“${field.title}”需要填写${field.type === 'integer' ? '可准确表示的整数' : '有限数字'}`)
      if (field.minimum !== undefined && number < field.minimum) throw new Error(`“${field.title}”不能小于 ${field.minimum}`)
      if (field.maximum !== undefined && number > field.maximum) throw new Error(`“${field.title}”不能大于 ${field.maximum}`)
      value = number
    } else if (field.type === 'boolean') {
      if (typeof raw !== 'boolean') throw new Error(`请选择“${field.title}”`)
    } else if (field.type === 'array') {
      if (!Array.isArray(raw) || new Set(raw).size !== raw.length || raw.some(item => !field.choices.some(option => option.value === item))) throw new Error(`请重新选择“${field.title}”`)
      if (field.minItems !== undefined && raw.length < field.minItems) throw new Error(`“${field.title}”至少选择 ${field.minItems} 项`)
      if (field.maxItems !== undefined && raw.length > field.maxItems) throw new Error(`“${field.title}”最多选择 ${field.maxItems} 项`)
    }
    entries.push([field.name, value])
  }
  const content = Object.fromEntries(entries)
  if (new TextEncoder().encode(JSON.stringify(content)).length > MAX_CONTENT_BYTES) throw new Error('回复内容超过 8 KiB，请减少填写内容')
  return content
}

function externalLink(value: string | undefined): URL | undefined {
  try {
    const url = new URL(value || '')
    if (url.protocol !== 'https:' || url.username || url.password) return undefined
    return url
  } catch { return undefined }
}

export function McpInputCard({ request, onRespond }: McpInputCardProps) {
  const key = JSON.stringify([request.id, request.run_id, request.bot_id, request.asset_id, request.mode])
  const prefix = useId()
  const [draft, setDraft] = useState<{ key: string; values: Values }>({ key, values: {} })
  const [ui, setUi] = useState<{ key: string; busy: boolean; error: string; action?: McpInputAction }>({ key, busy: false, error: '' })
  const [now, setNow] = useState(Date.now())
  const active = useRef<{ key: string; controller: AbortController; pending: boolean; finished: boolean } | null>(null)
  const expires = Number.isFinite(request.expires_at) && request.expires_at > 0 && request.expires_at <= 8.64e12 ? request.expires_at * 1000 : 0
  const expired = expires <= now
  const values = draft.key === key ? draft.values : {}
  const local = ui.key === key ? ui : { busy: false, error: '', action: undefined }
  const state: McpInputState = request.state !== 'waiting' ? request.state : expired ? 'expired'
    : local.action === 'accept' ? request.mode === 'form' ? 'answered' : 'accepted'
      : local.action === 'decline' ? 'declined' : local.action === 'cancel' ? 'cancelled' : 'waiting'
  const disabled = state !== 'waiting' || local.busy
  const link = request.mode === 'url' ? externalLink(request.url) : undefined
  const resource = ['roots', 'sampling', 'sampling-result'].includes(request.mode)
  let specification: McpInputField[] = [], schemaError = ''
  if (request.mode === 'form') {
    try { specification = fields(request.schema) }
    catch { schemaError = '此请求的表单暂不支持，请拒绝或取消后联系服务提供方。' }
  } else if (request.mode === 'url' && !link) schemaError = '外部页面地址不可用，请拒绝或取消此请求。'
  else if (resource && !object(request.details)) schemaError = '权限请求内容不完整，请拒绝或取消此请求。'

  useEffect(() => {
    // The callback has no AbortSignal argument. This controller fences local
    // completion only; cancelling the upstream request remains a parent duty.
    const context = { key, controller: new AbortController(), pending: false, finished: false }
    active.current = context
    setDraft({ key, values: {} }); setUi({ key, busy: false, error: '' }); setNow(Date.now())
    let timer: ReturnType<typeof setTimeout> | undefined
    function updateExpiry() {
      const remaining = expires - Date.now()
      setNow(Date.now())
      if (remaining > 0) timer = setTimeout(updateExpiry, Math.min(remaining, 2147483647))
    }
    updateExpiry()
    return () => { context.controller.abort(); clearTimeout(timer); if (active.current === context) active.current = null }
  }, [key, request.state, expires])

  function update(name: string, value: RawValue) {
    if (disabled) return
    setDraft(previous => ({ key, values: { ...(previous.key === key ? previous.values : {}), [name]: value } }))
    setUi(previous => previous.key === key ? { ...previous, error: '' } : { key, busy: false, error: '' })
  }
  async function respond(action: McpInputAction) {
    const context = active.current
    if (!context || context.key !== key || context.controller.signal.aborted || context.pending || context.finished || state !== 'waiting') return
    if (Date.now() >= expires) { setNow(Date.now()); return }
    let content: Record<string, unknown> | undefined
    if (action === 'accept') {
      if (schemaError) return
      try { if (request.mode === 'form') content = contentFor(specification, values) }
      catch (cause) { setUi({ key, busy: false, error: cause instanceof Error ? cause.message : '请检查填写内容' }); return }
    }
    context.pending = true
    setUi({ key, busy: true, error: '' })
    try {
      await onRespond(request.id, action, content)
      if (active.current !== context || context.controller.signal.aborted) return
      context.finished = true
      setDraft({ key, values: {} })
      setUi({ key, busy: false, error: '', action })
    } catch {
      if (active.current === context && !context.controller.signal.aborted) setUi({ key, busy: false, error: '回复未发送成功，请重试。' })
    } finally {
      context.pending = false
    }
  }

  return <section aria-label="外部服务输入请求" className="my-3 min-w-0 space-y-3 border-y border-slate-200 py-4 text-sm dark:border-slate-800">
    <div className="flex flex-wrap items-baseline justify-between gap-2">
      <p className="min-w-0 break-words font-medium">{request.asset_name || '外部服务'}{request.mode === 'roots' ? '请求共享工作区' : request.mode === 'sampling' ? '请求使用模型' : request.mode === 'sampling-result' ? '请求接收模型结果' : '请求补充信息'}</p>
      {expires > 0 && <time className="text-xs text-slate-500" dateTime={new Date(expires).toISOString()}>过期时间：{new Date(expires).toLocaleString()}</time>}
    </div>
    <p className="text-xs text-amber-800 dark:text-amber-300">{resource ? '仅授权本次请求。拒绝或取消后，不向外部服务发送此项内容。' : '由外部服务请求，勿填写密码/令牌'}</p>
    <p className="whitespace-pre-wrap break-words">{request.message}</p>
    {state !== 'waiting' ? <p role="status" className="text-slate-500">{stateLabels[state]}</p> : <form noValidate className="space-y-3" onSubmit={event => { event.preventDefault(); void respond('accept') }}>
      {schemaError && <p role="alert" className="text-rose-700 dark:text-rose-400">{schemaError}</p>}
      {resource && !schemaError && <pre className="max-h-80 overflow-y-auto whitespace-pre-wrap break-words rounded-md bg-slate-50 p-3 text-xs [overflow-wrap:anywhere] dark:bg-slate-950">{JSON.stringify(request.details, null, 2)}</pre>}
      {request.mode === 'form' && !schemaError && specification.map((field, index) => {
        const id = `${prefix}-${index}`, descriptionId = `${id}-description`
        const formatHint = field.type === 'string' && field.format ? formatHints[field.format] : undefined
        const describedBy = [field.description && descriptionId, formatHint && `${id}-format`].filter(Boolean).join(' ') || undefined
        const raw = Object.prototype.hasOwnProperty.call(values, field.name) ? values[field.name] : undefined
        const label = <>{field.title}{field.required && <span className="ml-1 text-xs text-slate-500">（必填）</span>}</>
        if (field.type === 'array') return <fieldset key={field.name} disabled={disabled} className="min-w-0 space-y-2" aria-describedby={field.description ? descriptionId : undefined}>
          <legend className="break-words">{label}</legend>
          {field.description && <p id={descriptionId} className="whitespace-pre-wrap break-words text-xs text-slate-500">{field.description}</p>}
          <div className="flex flex-wrap gap-x-4 gap-y-2">{field.choices.map((option, optionIndex) => <label key={option.value} className="flex min-w-0 items-start gap-2 break-words">
            <input type="checkbox" name={field.name} value={option.value} aria-label={`${field.title}：${option.title}`} className="mt-1 shrink-0" checked={Array.isArray(raw) && raw.includes(option.value)} onChange={event => {
              const selected = Array.isArray(raw) ? raw : []
              update(field.name, event.target.checked ? [...selected.filter(value => value !== option.value), option.value] : selected.filter(value => value !== option.value))
            }} /><span className="min-w-0 break-words">{option.title || `选项 ${optionIndex + 1}`}</span>
          </label>)}</div>
        </fieldset>
        return <div key={field.name} className="min-w-0 space-y-1">
          <label htmlFor={id} className="block break-words">{label}</label>
          {field.type === 'boolean' ? <select id={id} name={field.name} className={inputClass} disabled={disabled} aria-describedby={describedBy} value={raw === true ? 'true' : raw === false ? 'false' : ''} onChange={event => update(field.name, event.target.value === '' ? undefined : event.target.value === 'true')}>
            <option value="">请选择</option><option value="true">是</option><option value="false">否</option>
          </select> : field.type === 'string' && field.choices ? <select id={id} name={field.name} className={inputClass} disabled={disabled} aria-describedby={describedBy} value={raw === undefined ? '' : String(field.choices.findIndex(option => option.value === raw))} onChange={event => update(field.name, event.target.value === '' ? undefined : field.choices?.[Number(event.target.value)]?.value)}>
            <option value="">请选择</option>{field.choices.map((option, optionIndex) => <option key={option.value} value={String(optionIndex)}>{option.title || `选项 ${optionIndex + 1}`}</option>)}
          </select> : <input id={id} name={field.name} className={inputClass} type={field.type === 'string' ? 'text' : 'number'} inputMode={field.type === 'string' ? field.format === 'email' ? 'email' : field.format === 'uri' ? 'url' : 'text' : 'decimal'} step={field.type === 'integer' ? 1 : 'any'} maxLength={field.type === 'string' ? MAX_CONTENT_BYTES : undefined} disabled={disabled} autoComplete="off" aria-describedby={describedBy} value={typeof raw === 'string' ? raw : ''} onChange={event => update(field.name, event.target.value)} />}
          {field.description && <p id={descriptionId} className="whitespace-pre-wrap break-words text-xs text-slate-500">{field.description}</p>}
          {formatHint && <p id={`${id}-format`} className="text-xs text-slate-500">{formatHint}</p>}
        </div>
      })}
      {request.mode === 'url' && link && <a className="inline-block break-all text-blue-700 underline dark:text-blue-400" href={disabled ? undefined : link.href} target="_blank" rel="noopener noreferrer" referrerPolicy="no-referrer" aria-disabled={disabled} onClick={event => { if (disabled || Date.now() >= expires) { event.preventDefault(); setNow(Date.now()) } }}>打开外部页面（{link.hostname}）</a>}
      {local.error && <p role="alert" className="break-words text-rose-700 dark:text-rose-400">{local.error}</p>}
      <div className="flex flex-wrap gap-2">
        <Button type="submit" size="sm" disabled={disabled || !!schemaError}>{local.busy ? '正在发送…' : request.mode === 'form' ? '发送' : request.mode === 'roots' ? '共享本次目录' : request.mode === 'sampling' ? '允许本次模型调用' : request.mode === 'sampling-result' ? '发送给外部服务' : '确认完成'}</Button>
        <Button type="button" size="sm" variant="outline" disabled={disabled} onClick={() => void respond('decline')}>拒绝</Button>
        <Button type="button" size="sm" variant="outline" disabled={disabled} onClick={() => void respond('cancel')}>取消</Button>
      </div>
    </form>}
  </section>
}
