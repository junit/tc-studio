const CANONICAL_PREFIX = 'tc_studio_'

function key(prefix: string, suffix: string): string {
  return `${prefix}${suffix}`
}

/**
 * Read application-owned browser state from the TC Studio namespace.
 */
export function readTcStorage(storage: Storage, suffix: string): string | null {
  try {
    return storage.getItem(key(CANONICAL_PREFIX, suffix))
  } catch {
    return null
  }
}

export function writeTcStorage(storage: Storage, suffix: string, value: string): void {
  storage.setItem(key(CANONICAL_PREFIX, suffix), value)
}

export function removeTcStorage(storage: Storage, suffix: string): void {
  try {
    storage.removeItem(key(CANONICAL_PREFIX, suffix))
  } catch {
    // Clearing optional browser state should remain best effort.
  }
}
