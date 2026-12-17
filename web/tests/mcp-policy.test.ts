import assert from 'node:assert/strict'
import { test } from 'node:test'
import { inferApiAccessLevel, tokenizeActionName } from '../src/lib/mcp-policy.ts'

test('tokenizeActionName splits paths, underscores, and camelCase transitions', () => {
  assert.deepEqual(
    tokenizeActionName('im_open_login_svc/account_check'),
    ['im', 'open', 'login', 'svc', 'account', 'check'],
  )
  assert.deepEqual(
    tokenizeActionName('DescribePushBandwidthAndFluxList'),
    ['describe', 'push', 'bandwidth', 'and', 'flux', 'list'],
  )
})

test('inferApiAccessLevel classifies IM read endpoints, write endpoints, and high-risk flags accurately', () => {
  assert.equal(inferApiAccessLevel({ command: 'im_open_login_svc/account_check' }), 'read')
  assert.equal(inferApiAccessLevel({ command: 'profile/portrait_get' }), 'read')
  assert.equal(inferApiAccessLevel({ command: 'group_open_http_svc/get_group_info' }), 'read')
  assert.equal(inferApiAccessLevel({ command: 'openim/query_state' }), 'read')
  assert.equal(inferApiAccessLevel({ action: 'DescribePushBandwidthAndFluxList' }), 'read')

  assert.equal(inferApiAccessLevel({ command: 'openim/sendmsg' }), 'write')
  assert.equal(inferApiAccessLevel({ action: 'ModifyLivePlayDomainCert' }), 'write')
  assert.equal(inferApiAccessLevel({ command: 'group_open_http_svc/create_group' }), 'write')
  // Fail-closed default on ambiguous names without read verbs
  assert.equal(inferApiAccessLevel({ command: 'custom/do_something' }), 'write')

  assert.equal(
    inferApiAccessLevel({ action: 'DropLiveStream', is_high_risk: true }),
    'high_risk',
  )
  // Explicit backend preview classification overrides client heuristic
  assert.equal(
    inferApiAccessLevel({ command: 'im_open_login_svc/account_check' }, 'write'),
    'write',
  )
})
