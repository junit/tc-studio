import assert from 'node:assert/strict'
import { createRequire } from 'node:module'
import path from 'node:path'
import test from 'node:test'
import vm from 'node:vm'
import { build } from 'vite'

const webRoot = path.resolve(import.meta.dirname, '..')
const requireFromWeb = createRequire(path.join(webRoot, 'package.json'))

async function loadApiStoreBundle() {
  const built = await build({
    configFile: false,
    publicDir: false,
    logLevel: 'silent',
    resolve: {
      alias: {
        '@': path.join(webRoot, 'src'),
      },
    },
    build: {
      write: false,
      minify: false,
      lib: {
        entry: path.join(webRoot, 'src/stores/apiStore.ts'),
        formats: ['cjs'],
        fileName: 'apiStore',
      },
      rollupOptions: {
        external: (id, importer) => Boolean(importer) && !id.startsWith('.') && !id.startsWith('@/') && !id.startsWith(webRoot),
      },
    },
  })
  const chunk = (Array.isArray(built) ? built : [built])[0].output[0]
  return new vm.Script(chunk.code, { filename: 'apiStore.cjs' })
}

function makeMockApi(api_id: string, service_type: string) {
  return {
    api_id,
    name: api_id,
    service_type,
    category: '默认分组',
    subcategory: '',
    service_name: service_type,
    command: api_id,
    doc_url: '',
    description: '',
    fields: [],
    sample_payload: {},
  }
}

test('apiStore lazy loads per-service slices and caches loaded services cleanly', async () => {
  const script = await loadApiStoreBundle()

  const storageMap = new Map<string, string>()
  const mockLocalStorage = {
    getItem: (k: string) => storageMap.get(k) ?? null,
    setItem: (k: string, v: string) => {
      storageMap.set(k, String(v))
    },
    removeItem: (k: string) => {
      storageMap.delete(k)
    },
  }

  const fetchCalls: string[] = []
  const mockFetch = async (input: any) => {
    const url = String(input)
    fetchCalls.push(url)

    if (url === '/api/services') {
      return {
        ok: true,
        json: async () => ({
          status: 'success',
          data: [
            { id: 'im', name: '即时通信 IM', protocol: 'rest', api_count: 2 },
            { id: 'live', name: '云直播', protocol: 'api3', api_count: 1 },
            {
              id: 'billing_oa',
              name: '计费中心',
              protocol: 'openapi',
              api_count: 1,
              business_group: '交易',
              tags: ['核心'],
              active_env_id: 'dev',
              active_env_name: '开发环境',
              active_env_tag: 'DEV',
              base_url: 'https://dev-billing.example.com',
              environments: [
                { id: 'default', name: '生产环境', tag: 'PROD', base_url: 'https://prod-billing.example.com', auth_type: 'bearer', is_active: false },
                { id: 'dev', name: '开发环境', tag: 'DEV', base_url: 'https://dev-billing.example.com', auth_type: 'bearer', is_active: true },
              ],
            },
          ],
        }),
      }
    }
    if (url === '/api/apis?service=im') {
      return {
        ok: true,
        json: async () => ({
          status: 'success',
          data: [makeMockApi('c2c_send_msg', 'im'), makeMockApi('group_get_info', 'im')],
        }),
      }
    }
    if (url === '/api/apis?service=live') {
      return {
        ok: true,
        json: async () => ({
          status: 'success',
          data: [makeMockApi('DescribeLiveStreamState', 'live')],
        }),
      }
    }
    if (url === '/api/apis') {
      return {
        ok: true,
        json: async () => ({
          status: 'success',
          data: [
            makeMockApi('c2c_send_msg', 'im'),
            makeMockApi('group_get_info', 'im'),
            makeMockApi('DescribeLiveStreamState', 'live'),
            makeMockApi('billing_oa_getOrder', 'billing_oa'),
          ],
        }),
      }
    }
    throw new Error(`Unexpected fetch URL in test: ${url}`)
  }

  const mod = { exports: {} as any }
  const context = vm.createContext({
    module: mod,
    exports: mod.exports,
    require: requireFromWeb,
    fetch: mockFetch,
    localStorage: mockLocalStorage,
    console,
    setTimeout,
    clearTimeout,
    Date,
    Math,
    JSON,
    Map,
    Set,
    Promise,
    Error,
  })
  script.runInContext(context)
  const { useApiStore } = mod.exports

  // 1. Initial fetchApis only loads active service ('im'), NOT full '/api/apis'
  await useApiStore.getState().fetchApis()
  await new Promise((r) => setTimeout(r, 20))

  assert.ok(fetchCalls.includes('/api/services'))
  assert.ok(fetchCalls.includes('/api/apis?service=im'))
  assert.equal(fetchCalls.includes('/api/apis'), false)

  let st = useApiStore.getState()
  assert.equal(st.loadedServices.im, true)
  assert.equal(Boolean(st.loadedServices.live), false)
  assert.equal(st.allApisLoaded, false)
  assert.deepEqual(
    Array.from(st.apis, (a: any) => a.api_id),
    ['c2c_send_msg', 'group_get_info']
  )
  const billingSrv = st.cloudServices.find((s: any) => s.id === 'billing_oa')
  assert.equal(billingSrv?.businessGroup, '交易')
  assert.equal(billingSrv?.activeEnvTag, 'DEV')
  assert.equal(billingSrv?.environments?.length, 2)

  // 2. Switching to 'live' lazily loads '/api/apis?service=live' while preserving 'im' slice
  const beforeSwitchCount = fetchCalls.length
  useApiStore.getState().setActiveServiceId('live')
  await new Promise((r) => setTimeout(r, 20))

  assert.equal(fetchCalls.slice(beforeSwitchCount).includes('/api/apis?service=live'), true)
  st = useApiStore.getState()
  assert.equal(st.activeServiceId, 'live')
  assert.equal(st.loadedServices.live, true)
  assert.deepEqual(
    Array.from(st.apis, (a: any) => a.api_id).sort(),
    ['DescribeLiveStreamState', 'c2c_send_msg', 'group_get_info']
  )
  assert.equal(st.activeApi?.api_id, 'DescribeLiveStreamState')

  // 3. Switching back to already-loaded 'im' triggers ZERO extra network fetches
  const countBeforeImReturn = fetchCalls.length
  useApiStore.getState().setActiveServiceId('im')
  await new Promise((r) => setTimeout(r, 20))
  assert.equal(fetchCalls.length, countBeforeImReturn)
  assert.equal(useApiStore.getState().activeApi?.service_type, 'im')

  // 4. ensureAllApisLoaded fetches '/api/apis' once and caches
  await useApiStore.getState().ensureAllApisLoaded()
  const countAfterEnsure = fetchCalls.length
  assert.equal(fetchCalls.filter((u) => u === '/api/apis').length, 1)
  assert.equal(useApiStore.getState().allApisLoaded, true)
  assert.equal(useApiStore.getState().apis.length, 4)

  await useApiStore.getState().ensureAllApisLoaded()
  assert.equal(fetchCalls.length, countAfterEnsure)
})
