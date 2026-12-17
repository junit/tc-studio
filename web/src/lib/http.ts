function formatValidationItem(item: unknown): string {
  if (typeof item === 'string') return item
  if (!item || typeof item !== 'object') return String(item ?? '')
  const record = item as Record<string, unknown>
  const loc = Array.isArray(record.loc) ? record.loc.join('.') : ''
  const msg = typeof record.msg === 'string' ? record.msg : JSON.stringify(record)
  return loc ? `${loc}: ${msg}` : msg
}

/**
 * Extract a readable error message from a non-OK Fetch Response.
 * Handles FastAPI `detail` (string, list, or object), `message`, and non-JSON bodies.
 */
export async function extractApiError(res: Response, fallback: string): Promise<string> {
  try {
    const contentType = res.headers?.get?.('content-type') || ''
    if (contentType.includes('application/json')) {
      const data = await res.json()
      if (data && typeof data === 'object') {
        const detail = (data as Record<string, unknown>).detail
        if (typeof detail === 'string' && detail.trim()) return detail
        if (Array.isArray(detail) && detail.length > 0) {
          return detail.map(formatValidationItem).filter(Boolean).join('; ') || fallback
        }
        if (detail && typeof detail === 'object') {
          const detailRecord = detail as Record<string, unknown>
          if (typeof detailRecord.message === 'string' && detailRecord.message.trim()) {
            return detailRecord.message
          }
          return JSON.stringify(detail)
        }
        const message = (data as Record<string, unknown>).message
        if (typeof message === 'string' && message.trim()) return message
      }
    }
    const text = (await res.text()).trim()
    if (text) return text.slice(0, 300)
  } catch {
    // Ignore parse/stream errors and use fallback.
  }
  return res.status ? `${fallback} (${res.status})` : fallback
}
