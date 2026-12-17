/**
 * Copy text to the clipboard safely without throwing unhandled rejections.
 * Falls back to a hidden textarea + execCommand when navigator.clipboard is unavailable.
 */
export async function copyText(text: string): Promise<boolean> {
  if (!text) return false
  try {
    if (typeof navigator !== 'undefined' && navigator.clipboard?.writeText) {
      await navigator.clipboard.writeText(text)
      return true
    }
  } catch {
    // Fall back to execCommand below.
  }
  try {
    if (typeof document === 'undefined') return false
    const textarea = document.createElement('textarea')
    textarea.value = text
    textarea.setAttribute('readonly', 'true')
    textarea.style.position = 'fixed'
    textarea.style.opacity = '0'
    textarea.style.pointerEvents = 'none'
    document.body.appendChild(textarea)
    textarea.focus()
    textarea.select()
    const ok = typeof document.execCommand === 'function' ? document.execCommand('copy') : false
    textarea.remove()
    return ok
  } catch {
    return false
  }
}
