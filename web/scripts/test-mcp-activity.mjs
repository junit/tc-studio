/** Run: rtk proxy node web/scripts/test-mcp-activity.mjs. Actual TSX, no live network or data. */
import assert from 'node:assert/strict'
import { test } from 'node:test'
import { compileComponent, mountComponent } from './test-mcp-observation.mjs'

const compiled = await compileComponent('McpActivityInbox')
const activity = (overrides = {}) => ({
  id: 'activity-a', asset_id: 'asset-a', asset_name: '测试连接', kind: 'tool', name: '测试工具',
  bot_id: 'bot-a', run_id: 'run-a', state: 'running', progress: null, total: null,
  created_at: 1, updated_at: 2, error_code: null, ...overrides,
})
const mount = (t, overrides = {}) => mountComponent(t, compiled, 'McpActivityInbox', { botId: 'bot-a', runId: 'run-a', ...overrides })
async function loaded(t, activities = [activity()], overrides = {}) {
  const inbox = mount(t, overrides)
  inbox.sent[0].respond({ activities }); await inbox.flush()
  return inbox
}
const rows = inbox => inbox.elements().filter(element => element.type === 'li')

test('an idle conversation without a current run does not request or render past activities', t => {
  const inbox = mount(t, { runId: '' })
  assert.equal(inbox.sent.length, 0)
  assert.equal(inbox.text(), '')
})
test('a finished invocation leaves the conversation instead of creating a persistent activity area', async t => {
  const inbox = await loaded(t, [activity({ state: 'succeeded' })], { runId: 'run-a' })
  assert.equal(inbox.text(), '')
  assert.equal(rows(inbox).length, 0)
})
test('ending the run aborts pending reads and clears current progress without polling old history', async t => {
  const inbox = await loaded(t, [activity({ progress: 1, total: 3 })])
  inbox.advance(); const pending = inbox.sent[1]
  inbox.rerender({ runId: '' })
  assert.ok(pending.options.signal.aborted)
  assert.equal(inbox.text(), '')
  assert.equal(inbox.timerCount(), 0)
  pending.respond({ activities: [activity({ progress: 2, total: 3 })] }); await inbox.flush()
  inbox.advance(10000)
  assert.equal(inbox.text(), '')
  assert.equal(inbox.sent.length, 2)
})

test('empty BOT does not poll or render activity controls', t => {
  const inbox = mount(t, { botId: '' })
  assert.equal(inbox.sent.length, 0)
  assert.equal(inbox.text(), '')
})
test('activity polling uses encoded BOT, asset and run filters and only displays matching activities', async t => {
  const inbox = await loaded(t, [activity({ bot_id: 'bot /a', asset_id: 'asset /a', run_id: 'run /a' }), activity({ id: 'other-bot' })],
    { botId: 'bot /a', assetId: 'asset /a', runId: 'run /a' })
  assert.equal(inbox.sent[0].url, '/api/extensions/activities?bot_id=bot%20%2Fa&asset_id=asset%20%2Fa&run_id=run%20%2Fa')
  assert.equal(inbox.sent[0].options.cache, 'no-store')
  assert.equal(rows(inbox).length, 1)
  assert.equal(inbox.sent.length, 1)
})
test('zero progress is displayed literally and totals do not turn it into an indeterminate value', async t => {
  const inbox = await loaded(t, [activity({ progress: 0, total: 10 })])
  assert.ok(inbox.text().includes('0 / 10'))
  const progress = inbox.elements().find(element => element.type === 'progress')
  assert.equal(progress.props.value, 0)
  assert.equal(progress.props.max, 10)
})
test('nonfinite or absent progress is never rendered as a misleading percentage', async t => {
  const inbox = await loaded(t, [activity({ progress: Infinity, total: NaN })])
  assert.ok(!inbox.text().includes('Infinity'))
  assert.ok(!inbox.text().includes('NaN'))
  assert.equal(inbox.elements().filter(element => element.type === 'progress').length, 0)
})
test('only current work is visible and completed history never creates conversation rows', async t => {
  const history = Array.from({ length: 10 }, (_, i) => activity({ id: `done-${i}`, name: `已完成工具 ${i}`, state: 'succeeded', updated_at: i }))
  const inbox = await loaded(t, [...history, activity(), activity({ id: 'other-running', name: '第二项运行' })])
  assert.equal(rows(inbox).length, 2)
  assert.ok(!inbox.text().includes('已完成工具'))
  assert.equal(inbox.elements().filter(element => element.type === 'button' && element.props['aria-label']?.startsWith('取消 ')).length, 2)
})
test('cancelling posts only to the selected activity and duplicate events send once', async t => {
  const inbox = await loaded(t, [activity({ id: 'activity /a' })])
  const button = inbox.button('取消 测试工具')
  button.props.onClick(); button.props.onClick(); inbox.render()
  assert.equal(inbox.sent.length, 2)
  assert.equal(inbox.sent[1].url, '/api/extensions/activities/activity%20%2Fa/cancel')
  assert.equal(inbox.sent[1].method, 'POST')
  assert.equal(inbox.sent[1].options.body, undefined)
  assert.ok(inbox.button('取消 测试工具').props.disabled)
})
test('successful cancellation and terminal snapshots fence stale running records and old polls', async t => {
  const inbox = await loaded(t)
  inbox.advance(); const oldPoll = inbox.sent[1]
  await inbox.click('取消 测试工具')
  assert.ok(oldPoll.options.signal.aborted)
  inbox.sent[2].respond({ activity: activity({ state: 'cancelled' }) }); await inbox.flush()
  assert.equal(inbox.text(), '')
  inbox.sent[3].respond({ activities: [activity()] }); await inbox.flush()
  oldPoll.respond({ activities: [activity()] }); await inbox.flush()
  assert.equal(inbox.text(), '')
  assert.equal(inbox.elements().filter(element => element.props['aria-label'] === '取消 测试工具').length, 0)
  assert.equal(inbox.timerCount(), 1)
})
test('a terminal activity observed by polling cannot later return to running', async t => {
  const inbox = await loaded(t, [activity({ state: 'failed' })])
  inbox.advance(); inbox.sent[1].respond({ activities: [activity()] }); await inbox.flush()
  assert.equal(inbox.text(), '')
  assert.equal(inbox.elements().filter(element => element.props['aria-label'] === '取消 测试工具').length, 0)
})
for (const state of ['succeeded', 'failed', 'cancelled']) {
  test(`${state} remains hidden when late running progress and terminal snapshots arrive`, async t => {
    const inbox = await loaded(t, [activity({ state, progress: 4, total: 10, updated_at: 5 })])
    inbox.advance(); inbox.sent[1].respond({ activities: [activity({ progress: 9, total: 10, updated_at: 4 })] }); await inbox.flush()
    inbox.advance(); inbox.sent[2].respond({ activities: [activity({ state, progress: 8, total: 10, updated_at: 4 })] }); await inbox.flush()
    assert.equal(inbox.text(), '')
    assert.equal(inbox.elements().filter(element => element.type === 'progress').length, 0)
    assert.equal(inbox.elements().filter(element => element.props['aria-label'] === '取消 测试工具').length, 0)
  })
}
test('a newer terminal poll wins over an overlapping older read', async t => {
  const inbox = await loaded(t)
  inbox.advance(); inbox.sent[1].reject(); await inbox.flush()
  await inbox.click('重试同步'); const old = inbox.sent[2]
  await inbox.click('重试同步')
  assert.ok(old.options.signal.aborted)
  inbox.sent[3].respond({ activities: [activity({ state: 'succeeded', progress: 10, total: 10, updated_at: 4 })] }); await inbox.flush()
  old.respond({ activities: [activity({ progress: 3, total: 10, updated_at: 3 })] }); await inbox.flush()
  assert.equal(inbox.text(), '')
  assert.equal(inbox.timerCount(), 1)
})
test('polling a terminal result during cancellation fences a late running acknowledgement', async t => {
  const inbox = await loaded(t)
  await inbox.click('取消 测试工具'); const cancel = inbox.sent[1]
  inbox.advance(); inbox.sent[2].respond({ activities: [activity({ state: 'cancelled', progress: 2, total: 10, updated_at: 4 })] }); await inbox.flush()
  cancel.respond({ activity: activity({ progress: 2, total: 10, updated_at: 3 }) }); await inbox.flush()
  assert.equal(inbox.text(), '')
  assert.ok(!inbox.text().includes('正在取消…'))
  assert.equal(inbox.elements().filter(element => element.props['aria-label'] === '取消 测试工具').length, 0)
})
test('a running continuation may legitimately reset progress without exposing a leg identifier', async t => {
  const inbox = await loaded(t, [activity({ progress: 8, total: 10, updated_at: 3 })])
  inbox.advance(); inbox.sent[1].respond({ activities: [activity({ progress: null, total: null, updated_at: 4 })] }); await inbox.flush()
  assert.ok(!inbox.text().includes('8 / 10'))
  assert.equal(inbox.elements().filter(element => element.type === 'progress').length, 0)
  inbox.advance(); inbox.sent[2].respond({ activities: [activity({ progress: 0, total: 2, updated_at: 5 })] }); await inbox.flush()
  assert.ok(inbox.text().includes('0 / 2'))
  assert.ok(!inbox.button('取消 测试工具').props.disabled)
})
test('a cancellation acknowledgement may remain running until polling confirms termination', async t => {
  const inbox = await loaded(t)
  await inbox.click('取消 测试工具')
  inbox.sent[1].respond({ activity: activity() }); await inbox.flush()
  assert.ok(!inbox.text().includes('取消活动失败'))
  assert.ok(inbox.button('取消 测试工具').props.disabled)
  assert.ok(inbox.text().includes('正在取消…'))
  inbox.sent[2].respond({ activities: [activity({ state: 'cancelled' })] }); await inbox.flush()
  assert.equal(inbox.text(), '')
  assert.ok(!inbox.text().includes('正在取消…'))
})
test('old BOT polls are aborted and cannot replace the current BOT activities', async t => {
  const inbox = mount(t), old = inbox.sent[0]
  inbox.rerender({ botId: 'bot-b' })
  assert.ok(old.options.signal.aborted)
  inbox.sent[1].respond({ activities: [activity({ bot_id: 'bot-b', name: '当前工具' })] }); await inbox.flush()
  old.respond({ activities: [activity({ name: '旧工具' })] }); await inbox.flush()
  assert.ok(inbox.text().includes('当前工具'))
  assert.ok(!inbox.text().includes('旧工具'))
  assert.equal(inbox.timerCount(), 1)
})
for (const outcome of ['success', 'failure']) {
  test(`late ${outcome} of an old BOT cancel cannot clear new busy state or refresh the new BOT`, async t => {
    const inbox = await loaded(t)
    await inbox.click('取消 测试工具'); const old = inbox.sent[1]
    inbox.rerender({ botId: 'bot-b' })
    inbox.sent[2].respond({ activities: [activity({ id: 'activity-b', bot_id: 'bot-b', name: '当前工具' })] }); await inbox.flush()
    await inbox.click('取消 当前工具')
    const count = inbox.sent.length
    if (outcome === 'success') old.respond({ activity: activity({ state: 'cancelled' }) })
    else old.reject()
    await inbox.flush()
    assert.equal(inbox.sent.length, count)
    assert.ok(inbox.button('取消 当前工具').props.disabled)
    assert.ok(!inbox.text().includes('测试工具'))
    assert.ok(!inbox.text().includes('取消活动失败'))
  })
}
test('identity changes fence late cancellation and the next render starts a clean identity view', async t => {
  const inbox = await loaded(t)
  await inbox.click('取消 测试工具'); const old = inbox.sent[1]
  inbox.changeIdentity('synthetic-second-identity', false)
  old.respond({ activity: activity({ state: 'cancelled' }) }); await inbox.flush()
  assert.equal(inbox.sent.length, 2)
  assert.ok(!inbox.text().includes('已取消'))
  inbox.rerender()
  assert.ok(old.options.signal.aborted)
  assert.equal(inbox.text(), '')
  assert.equal(inbox.sent[2].options.headers.Authorization, 'Bearer synthetic-second-identity')
})
for (const outcome of ['success', 'denied']) {
  test(`old identity ${outcome} cannot overwrite or stop polling for the same BOT and activity IDs`, async t => {
    const inbox = await loaded(t, [activity({ state: 'failed', progress: 1, total: 10 })])
    inbox.advance(); const old = inbox.sent[1]
    inbox.changeIdentity('synthetic-second-identity')
    assert.ok(old.options.signal.aborted)
    inbox.sent[2].respond({ activities: [activity({ name: '当前身份工具', progress: 3, total: 10 })] }); await inbox.flush()
    if (outcome === 'success') old.respond({ activities: [activity({ state: 'failed', progress: 1, total: 10 })] })
    else old.respond({}, 403)
    await inbox.flush()
    assert.ok(inbox.text().includes('当前身份工具'))
    assert.ok(inbox.text().includes('3 / 10'))
    assert.ok(!inbox.text().includes('失败'))
    assert.ok(!inbox.text().includes('核对权限'))
    assert.equal(inbox.timerCount(), 1)
  })
  test(`old identity cancel ${outcome} cannot finish a new identity cancellation with reused activity IDs`, async t => {
    const inbox = await loaded(t)
    await inbox.click('取消 测试工具'); const old = inbox.sent[1]
    inbox.changeIdentity('synthetic-second-identity')
    inbox.sent[2].respond({ activities: [activity({ name: '当前身份工具' })] }); await inbox.flush()
    await inbox.click('取消 当前身份工具')
    const count = inbox.sent.length
    if (outcome === 'success') old.respond({ activity: activity({ state: 'cancelled' }) })
    else old.respond({}, 403)
    await inbox.flush()
    assert.equal(inbox.sent.length, count)
    assert.ok(inbox.button('取消 当前身份工具').props.disabled)
    assert.ok(!inbox.text().includes('已取消'))
    assert.ok(!inbox.text().includes('核对权限'))
    assert.equal(inbox.timerCount(), 1)
  })
}
test('asset and run target switches fence old progress and reset settled snapshots', async t => {
  const inbox = await loaded(t, [activity({ state: 'succeeded' })], { assetId: 'asset-a', runId: 'run-a' })
  inbox.advance(); const old = inbox.sent[1]
  inbox.rerender({ assetId: 'asset-b', runId: 'run-b' })
  assert.ok(old.options.signal.aborted)
  inbox.sent[2].respond({ activities: [activity({ asset_id: 'asset-b', run_id: 'run-b', progress: 0, total: 3 })] }); await inbox.flush()
  old.respond({ activities: [activity({ progress: 99, total: 100 })] }); await inbox.flush()
  assert.ok(inbox.text().includes('0 / 3'))
  assert.ok(!inbox.text().includes('99 / 100'))
  assert.ok(!inbox.text().includes('已完成'))
  await inbox.click('取消 测试工具')
  assert.equal(inbox.sent.at(-1).method, 'POST')
})
test('a network failure retains current activities and one later success clears the error', async t => {
  const inbox = await loaded(t)
  inbox.advance(); inbox.sent[1].reject(); await inbox.flush()
  assert.ok(inbox.text().includes('测试工具'))
  assert.ok(inbox.text().includes('活动暂时无法同步'))
  assert.ok(!inbox.text().includes('private network detail'))
  assert.equal(inbox.timerCount(), 1)
  inbox.advance(); inbox.sent[2].respond({ activities: [activity({ progress: 2, total: 3 })] }); await inbox.flush()
  assert.ok(!inbox.text().includes('活动暂时无法同步'))
  assert.ok(inbox.text().includes('2 / 3'))
  assert.equal(inbox.timerCount(), 1)
})
test('a failed cancel releases busy, preserves running work and permits a retry without showing remote details', async t => {
  const inbox = await loaded(t)
  await inbox.click('取消 测试工具')
  inbox.sent[1].respond({ detail: 'private remote message' }, 500); await inbox.flush()
  assert.ok(!inbox.button('取消 测试工具').props.disabled)
  assert.ok(inbox.text().includes('取消活动失败'))
  assert.ok(!inbox.text().includes('private remote message'))
  await inbox.click('取消 测试工具')
  assert.equal(inbox.sent.at(-1).method, 'POST')
})
test('a successful automatic poll cannot erase a failed cancellation before an explicit retry', async t => {
  const inbox = await loaded(t)
  await inbox.click('取消 测试工具')
  inbox.sent[1].respond({}, 500); await inbox.flush()
  inbox.sent[2].respond({ activities: [activity()] }); await inbox.flush()
  assert.ok(inbox.text().includes('取消活动失败，请核对状态后重试'))
  assert.ok(!inbox.button('取消 测试工具').props.disabled)
  await inbox.click('取消 测试工具')
  assert.ok(!inbox.text().includes('取消活动失败'))
})
for (const status of [401, 403]) {
  test(`HTTP ${status} on polling clears activities, stops timers and permits explicit recovery`, async t => {
    const inbox = await loaded(t)
    inbox.advance(); inbox.sent[1].respond({}, status); await inbox.flush()
    assert.equal(rows(inbox).length, 0)
    assert.equal(inbox.timerCount(), 0)
    inbox.advance(10000); assert.equal(inbox.sent.length, 2)
    await inbox.click('重试同步')
    inbox.sent[2].respond({ activities: [activity()] }); await inbox.flush()
    assert.equal(rows(inbox).length, 1)
    assert.equal(inbox.timerCount(), 1)
  })
  test(`HTTP ${status} on cancelling also stops polling`, async t => {
    const inbox = await loaded(t)
    await inbox.click('取消 测试工具')
    inbox.sent[1].respond({}, status); await inbox.flush()
    assert.equal(rows(inbox).length, 0)
    assert.equal(inbox.timerCount(), 0)
    inbox.advance(10000); assert.equal(inbox.sent.length, 2)
  })
}
test('remote names remain text and unlisted payload fields are never rendered', async t => {
  const markup = '<img src=x onerror=alert(1)> **tool**'
  const inbox = await loaded(t, [activity({ asset_name: markup, name: markup, arguments: 'hidden arguments', result: 'hidden result', message: 'hidden message', error_code: 'hidden error detail' })])
  assert.ok(inbox.text().includes(markup))
  assert.ok(!inbox.text().includes('hidden'))
  assert.ok(inbox.elements().every(element => !element.props.dangerouslySetInnerHTML))
  assert.ok(!inbox.elements().some(element => element.type === 'img'))
})
test('unmount aborts all in-flight work and ignores late success or rejection', async t => {
  const inbox = await loaded(t)
  await inbox.click('取消 测试工具'); const cancel = inbox.sent[1]
  inbox.advance(); const poll = inbox.sent[2]
  inbox.unmount()
  assert.ok(cancel.options.signal.aborted)
  assert.ok(poll.options.signal.aborted)
  cancel.reject(); poll.respond({ activities: [activity()] }); await inbox.flush()
})
