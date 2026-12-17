import { create } from 'zustand'
import { extractApiError } from '@/lib/http'
import { DEFAULT_TIM_DOMAIN } from '@/lib/defaults'

export interface Environment {
  id: string
  name: string
  tag: string
  visibility?: 'tenant' | 'personal'
  remark: string
  sdkappid: number
  secret_key: string
  admin_user: string
  domain: string
  delay_sec: number
  has_secret?: boolean
  tc_secret_id?: string
  tc_secret_key?: string
  tc_region?: string
  tc_endpoint?: string
  live_push_domain?: string
  live_play_domain?: string
  live_push_key?: string
  live_play_key?: string
  has_tc_secret?: boolean
}

export interface TimConfig {
  sdkappid: number
  secret_key: string
  admin_user: string
  domain: string
  delay_sec: number
  tc_secret_id?: string
  tc_secret_key?: string
  tc_region?: string
  tc_endpoint?: string
  live_push_domain?: string
  live_play_domain?: string
  live_push_key?: string
  live_play_key?: string
}

interface ConfigState {
  environments: Environment[]
  activeEnvId: string
  activeEnv: Environment | null
  config: TimConfig
  storageBackend: 'vault' | 'file'
  vaultEncrypted: boolean
  isLoading: boolean
  hasLoaded: boolean
  isSaving: boolean
  isTesting: boolean
  testResult: {
    is_ok: boolean
    cost_ms?: number
    message?: string
  } | null

  fetchEnvironments: (options?: { force?: boolean }) => Promise<void>
  fetchConfig: () => Promise<void>
  switchEnvironment: (envId: string) => Promise<boolean>
  saveEnvironment: (env: Partial<Environment>) => Promise<{ success: boolean; data?: Environment; message?: string }>
  deleteEnvironment: (envId: string) => Promise<{ success: boolean; message?: string }>
  testConnection: (envId?: string, service?: string) => Promise<void>
}

let inFlightEnvironmentsRequest: Promise<void> | null = null

export const useConfigStore = create<ConfigState>((set, get) => ({
  environments: [],
  activeEnvId: '',
  activeEnv: null,
  storageBackend: 'vault',
  vaultEncrypted: true,
  config: {
    sdkappid: 0,
    secret_key: '',
    admin_user: 'administrator',
    domain: DEFAULT_TIM_DOMAIN,
    delay_sec: 0.05,
  },
  isLoading: false,
  hasLoaded: false,
  isSaving: false,
  isTesting: false,
  testResult: null,

  fetchEnvironments: async (options) => {
    if (!options?.force && get().hasLoaded) return
    if (!options?.force && inFlightEnvironmentsRequest) return inFlightEnvironmentsRequest
    const reqPromise = (async () => {
      set({ isLoading: true })
      try {
        const res = await fetch('/api/environments')
        const json = await res.json()
        if (json.status === 'success' && json.data) {
          const { active_env_id, active_env, environments, storage_backend, vault_encrypted } = json.data
          set({
            environments: environments || [],
            activeEnvId: active_env_id || '',
            activeEnv: active_env || null,
            storageBackend: storage_backend || 'vault',
            vaultEncrypted: vault_encrypted !== undefined ? Boolean(vault_encrypted) : true,
            config: active_env ? {
              sdkappid: active_env.sdkappid,
              secret_key: active_env.secret_key,
              admin_user: active_env.admin_user,
              domain: active_env.domain,
              delay_sec: active_env.delay_sec,
              tc_secret_id: active_env.tc_secret_id,
              tc_secret_key: active_env.tc_secret_key,
              tc_region: active_env.tc_region,
              tc_endpoint: active_env.tc_endpoint,
              live_push_domain: active_env.live_push_domain,
              live_play_domain: active_env.live_play_domain,
              live_push_key: active_env.live_push_key,
              live_play_key: active_env.live_play_key,
            } : get().config,
            isLoading: false,
            hasLoaded: true,
          })
        } else {
          set({ isLoading: false, hasLoaded: true })
        }
      } catch (e) {
        console.error('Fetch environments failed', e)
        set({ isLoading: false, hasLoaded: true })
      } finally {
        if (inFlightEnvironmentsRequest === reqPromise) {
          inFlightEnvironmentsRequest = null
        }
      }
    })()
    inFlightEnvironmentsRequest = reqPromise
    return reqPromise
  },

  fetchConfig: async () => {
    // Calling fetchEnvironments keeps both environments and config synchronized
    await get().fetchEnvironments({ force: true })
  },

  switchEnvironment: async (envId: string) => {
    try {
      const res = await fetch('/api/environments/switch', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ env_id: envId }),
      })
      const json = await res.json()
      if (json.status === 'success') {
        await get().fetchEnvironments({ force: true })
        return true
      }
    } catch (e) {
      console.error('Switch environment failed', e)
    }
    return false
  },

  saveEnvironment: async (envData: Partial<Environment>) => {
    set({ isSaving: true })
    try {
      const res = await fetch('/api/environments/save', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(envData),
      })
      if (!res.ok) {
        const message = await extractApiError(res, '保存失败')
        set({ isSaving: false })
        return { success: false, message }
      }
      const json = await res.json()
      if (json.status === 'success') {
        await get().fetchEnvironments({ force: true })
        set({ isSaving: false })
        return { success: true, data: json.data }
      } else {
        set({ isSaving: false })
        return { success: false, message: json.detail || json.message || '保存失败' }
      }
    } catch (e: any) {
      console.error('Save environment failed', e)
      set({ isSaving: false })
      return { success: false, message: e.message || '网络请求异常' }
    }
  },

  deleteEnvironment: async (envId: string) => {
    try {
      const res = await fetch(`/api/environments/${envId}`, {
        method: 'DELETE',
      })
      if (!res.ok) {
        return { success: false, message: await extractApiError(res, '删除失败') }
      }
      const json = await res.json()
      if (json.status === 'success') {
        await get().fetchEnvironments({ force: true })
        return { success: true }
      } else {
        return { success: false, message: json.detail || json.message || '删除失败' }
      }
    } catch (e: any) {
      return { success: false, message: e.message || '网络请求异常' }
    }
  },

  testConnection: async (envId?: string, service?: string) => {
    set({ isTesting: true, testResult: null })
    try {
      const res = await fetch('/api/environments/test', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          ...(envId ? { env_id: envId } : {}),
          ...(service ? { service } : {}),
        }),
      })
      if (!res.ok) {
        const errMsg = await extractApiError(res, '连接或鉴权失败')
        set({
          isTesting: false,
          testResult: { is_ok: false, message: errMsg },
        })
        return
      }
      const json = await res.json()
      set({
        isTesting: false,
        testResult: {
          is_ok: json.is_ok ?? false,
          cost_ms: json.cost_ms,
          message: json.message || (json.is_ok ? '通信正常，鉴权通过' : '连接或鉴权失败'),
        },
      })
    } catch (e: any) {
      set({
        isTesting: false,
        testResult: {
          is_ok: false,
          message: e.message || '网络请求异常',
        },
      })
    }
  },
}))
