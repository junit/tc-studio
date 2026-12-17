export const DEFAULT_PROVIDER_ID = 'deepseek'
export const DEFAULT_MODEL_NAME = 'deepseek-chat'
export const DEFAULT_BASE_URL = 'https://api.deepseek.com'

export const DEFAULT_TIM_DOMAIN = 'console.tim.qq.com'
export const DEFAULT_TC_REGION = 'ap-guangzhou'
export const DEFAULT_SDK_APP_ID = 1400000000

export interface ServiceAppearanceMeta {
  id: string
  name: string
  shortName: string
  tag: string
  description: string
  iconName: 'message' | 'video' | 'cloud'
  badgeColor: string
  docUrl?: string
  protocol?: 'rest' | 'api3' | 'openapi'
  default_version?: string
  api_count?: number
}

const BADGE_COLOR_CLASSES: Record<string, string> = {
  emerald:
    'bg-emerald-50 dark:bg-emerald-950/60 text-emerald-700 dark:text-emerald-400 border-emerald-200 dark:border-emerald-800',
  blue: 'bg-blue-50 dark:bg-blue-950/60 text-blue-700 dark:text-blue-400 border-blue-200 dark:border-blue-800',
  purple:
    'bg-purple-50 dark:bg-purple-950/60 text-purple-700 dark:text-purple-400 border-purple-200 dark:border-purple-800',
}

const DOT_COLOR_CLASSES: Record<string, string> = {
  emerald: 'bg-emerald-500',
  blue: 'bg-blue-500',
  purple: 'bg-purple-500',
}

const ACTIVE_CARD_CLASSES: Record<string, string> = {
  emerald:
    'bg-emerald-50/90 dark:bg-emerald-950/50 text-emerald-700 dark:text-emerald-300 border-emerald-200/80 dark:border-emerald-800/80 shadow-2xs',
  blue: 'bg-blue-50/90 dark:bg-blue-950/50 text-blue-700 dark:text-blue-300 border-blue-200/80 dark:border-blue-800/80 shadow-2xs',
  purple:
    'bg-purple-50/90 dark:bg-purple-950/50 text-purple-700 dark:text-purple-300 border-purple-200/80 dark:border-purple-800/80 shadow-2xs',
}

export function getServiceBadgeClasses(badgeColor?: string): string {
  return BADGE_COLOR_CLASSES[badgeColor || ''] || BADGE_COLOR_CLASSES.purple
}

export function getServiceDotClass(badgeColor?: string): string {
  return DOT_COLOR_CLASSES[badgeColor || ''] || DOT_COLOR_CLASSES.blue
}

export function getServiceActiveCardClasses(badgeColor?: string): string {
  return ACTIVE_CARD_CLASSES[badgeColor || ''] || ACTIVE_CARD_CLASSES.blue
}

export function getServiceMeta<T extends ServiceAppearanceMeta>(
  services: T[],
  serviceId?: string | null,
): T {
  const normalized = (serviceId || 'im').toLowerCase()
  const found = services.find((item) => item.id.toLowerCase() === normalized)
  if (found) return found
  const upper = normalized.toUpperCase()
  return {
    id: normalized,
    name: `腾讯云 ${upper}`,
    shortName: upper,
    tag: upper,
    description: `腾讯云 ${upper} 云产品接口`,
    iconName: 'cloud',
    badgeColor: 'purple',
    protocol: normalized === 'im' ? 'rest' : 'api3',
  } as T
}
