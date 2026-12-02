import { describe, expect, mock, test } from 'claude-code/testing'

// Invented data only: this repo is public.
const ME = 'aaaaaaaa-1111-2222-3333-444444444444'
const OTHER = 'bbbbbbbb-1111-2222-3333-444444444444'
const GET_TASK = 'mcp__plugin_missioncache_pm__get_task'
const NEW_PROJECT = 'mcp__plugin_missioncache_pm__create_missioncache_files'
const TURN_OVER = { reason: 'answer', answer: 'Loaded.', durationMs: 900, isAborted: false, turnId: 't1' } as const
const bound = (title?: string, sessionId = ME) => ({ session_bound: true, bound_session_id: sessionId, ...(title ? { session_title: title } : {}) })

// The world beneath the mod: what each tool answers, whether /rename works,
// and a record of the commands the mod runs and the titles it reports.
function world(on: any, answers: Record<string, Record<string, unknown>>, renameFails = false) {
  const seen = { commands: [] as { command: string; args: string }[], reported: [] as unknown[] }
  on('session.id', () => ({ value: ME }))
  on('tool.call', (_$: unknown, e: any) => ({ result: answers[e.tool], text: JSON.stringify(answers[e.tool]) }))
  on('command.run', (_$: unknown, e: any) => {
    if (renameFails) throw new Error('the name could not be saved')
    seen.commands.push({ command: e.command, args: e.args })
    return { text: '' }
  })
  on('mcp.call', (_$: unknown, e: any) => {
    if (e.args?.applied_title) seen.reported.push(e.args.applied_title)
    return { value: { content: [{ type: 'text', text: '{"success": true}' }], isError: false } }
  })
  on('session.usage', () => ({ value: { context: {} } }))
  on('turn.complete', () => ({ text: '' }))
  for (const event of ['ui.log', 'ui.toast']) on(event, () => ({ value: undefined }))
  const clock = mock.clock(on)
  // One turn: the model calls the tools in order, then the turn ends.
  const turn = async ($: any, ...tools: string[]) => {
    for (const tool of tools) await $.tool.call({ tool, project_name: 'api-gateway' })
    await clock.settle()
    const duringTheTurn = [...seen.commands]
    await $.turn.complete(TURN_OVER)
    await clock.settle()
    return duringTheTurn
  }
  return { seen, turn }
}

describe('session title: a project bound in the middle of a turn', () => {
  test('the session is renamed once the turn is over, not during it', async ($, on) => {
    const { seen, turn } = world(on, { [GET_TASK]: bound('api-gateway-2') })
    const duringTheTurn = await turn($, GET_TASK)
    expect(duringTheTurn).toEqual([])
    expect(seen.commands).toEqual([{ command: 'rename', args: 'api-gateway-2' }])
  })

  test('the new title is reported, so peers find the session under the name it shows', async ($, on) => {
    const { seen, turn } = world(on, { [GET_TASK]: bound('api-gateway') })
    await turn($, GET_TASK)
    expect(seen.reported).toEqual(['api-gateway'])
  })

  test('a rename that failed reports nothing', async ($, on) => {
    const { seen, turn } = world(on, { [GET_TASK]: bound('api-gateway') }, true)
    await turn($, GET_TASK)
    expect(seen.reported).toEqual([])
  })

  test('it is renamed once, not again on the turns that follow', async ($, on) => {
    const { seen, turn } = world(on, { [GET_TASK]: bound('api-gateway') })
    await turn($, GET_TASK)
    await $.turn.complete({ ...TURN_OVER, turnId: 't2' })
    expect(seen.commands).toHaveLength(1)
  })

  test('a session that already carries its title is left alone', async ($, on) => {
    const { seen, turn } = world(on, { [GET_TASK]: bound() })
    await turn($, GET_TASK)
    expect(seen.commands).toEqual([])
  })

  test('the last bind of the turn decides: a fork binds its parent, then its child', async ($, on) => {
    // The hook titled the session after the child when the prompt named it,
    // so the child's bind asks for nothing. The parent's title must not win.
    const { seen, turn } = world(on, { [GET_TASK]: bound('api-gateway'), [NEW_PROJECT]: bound() })
    await turn($, GET_TASK, NEW_PROJECT)
    expect(seen.commands).toEqual([])
  })

  test('a bind of another session does not rename this one', async ($, on) => {
    const { seen, turn } = world(on, { [GET_TASK]: bound('api-gateway', OTHER) })
    await turn($, GET_TASK)
    expect(seen.commands).toEqual([])
  })

  test('a title that is not a plain name is never typed into a command', async ($, on) => {
    const { seen, turn } = world(on, { [GET_TASK]: bound('x; /clear') })
    await turn($, GET_TASK)
    expect(seen.commands).toEqual([])
  })

  test("another server's tool cannot rename the session", async ($, on) => {
    const { seen, turn } = world(on, { mcp__other__get_task: bound('api-gateway') })
    await turn($, 'mcp__other__get_task')
    expect(seen.commands).toEqual([])
  })
})
