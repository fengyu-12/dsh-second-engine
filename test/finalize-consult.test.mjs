import test from 'node:test'
import assert from 'node:assert/strict'
import { mkdtempSync, rmSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import fs from 'node:fs/promises'
import { syncBuiltinESMExports } from 'node:module'

test('挂住的 consult 写入不阻塞收尾，重复 finalize 只落定一次', async t => {
  const home = mkdtempSync(join(tmpdir(), 'finalize-consult-'))
  const previousHome = process.env.HOME
  process.env.HOME = home
  t.after(() => {
    if (previousHome === undefined) delete process.env.HOME
    else process.env.HOME = previousHome
    rmSync(home, { recursive: true, force: true })
  })
  const { recordConsult, consultsForTask, consults } = await import('../src/consult-journal.js')
  const { finalizeJob, isFinalizingJob } = await import('../src/index.js')
  const task = { id: 'blocked-write', engine: 'codex', status: 'running', output: 'answer', endedAt: null }
  let release
  const stalled = new Promise(resolve => { release = resolve })
  const append = t.mock.method(fs, 'appendFile', () => stalled)
  syncBuiltinESMExports()
  t.after(() => {
    append.mock.restore()
    syncBuiltinESMExports()
    release()
  })
  recordConsult({ id: 'write-1', at: Date.now(), taskId: task.id, stuckContext: 'pending consult' })
  const first = finalizeJob(task, 0, 'done')
  assert.equal(isFinalizingJob(task), true)
  assert.equal(await finalizeJob(task, 1, 'error'), false)
  let writeTimer
  const deadline = new Promise((_, reject) => {
    writeTimer = setTimeout(() => reject(new Error('finalize still running after 3s')), 3000)
  })
  t.after(() => clearTimeout(writeTimer))
  assert.equal(await Promise.race([first, deadline]), true)
  assert.equal(task.status, 'done')
  assert.ok(task.endedAt)
  assert.match(task.output, /pending consult/)
  assert.equal(isFinalizingJob(task), false)
  assert.equal(await finalizeJob(task, 1, 'error'), false)
  release()
  await new Promise(resolve => setImmediate(resolve))

  const readTask = { id: 'blocked-read', engine: 'codex', status: 'running', output: 'answer', endedAt: null }
  let releaseRead
  const stalledRead = new Promise(resolve => { releaseRead = resolve })
  const open = t.mock.method(fs, 'open', async () => ({
    async *readLines() { await stalledRead },
    async close() {},
  }))
  syncBuiltinESMExports()
  t.after(() => {
    open.mock.restore()
    syncBuiltinESMExports()
    releaseRead()
  })
  const readFinalize = finalizeJob(readTask, 0, 'done')
  let readTimer
  const readDeadline = new Promise((_, reject) => {
    readTimer = setTimeout(() => reject(new Error('finalize still running after 3s on consult read')), 3000)
  })
  t.after(() => clearTimeout(readTimer))
  assert.equal(await Promise.race([readFinalize, readDeadline]), true)
  assert.equal(readTask.status, 'done')
  assert.ok(readTask.endedAt)
  assert.equal(isFinalizingJob(readTask), false)

  releaseRead()
  await new Promise(resolve => setImmediate(resolve))
  open.mock.restore()
  append.mock.restore()
  syncBuiltinESMExports()

  const errorTask = { id: 'journal-error', engine: 'codex', status: 'running', output: 'answer', endedAt: null }
  const failedOpen = t.mock.method(fs, 'open', async () => { throw new Error('journal unavailable') })
  syncBuiltinESMExports()
  assert.equal(await finalizeJob(errorTask, 0, 'done'), true)
  assert.equal(errorTask.status, 'done')
  assert.ok(errorTask.endedAt)
  assert.equal(isFinalizingJob(errorTask), false)
  failedOpen.mock.restore()
  syncBuiltinESMExports()

  // The recent cache only holds the newest 20 entries. Journal scan must still return old matches,
  // preserve journal order, and avoid adding duplicates from the cache.
  const manyTaskId = 'many-consults'
  const entries = Array.from({ length: 25 }, (_, i) => ({
    id: `many-${i}`, at: Date.now() + i, taskId: manyTaskId, task: `task ${i}`,
  }))
  const journalPath = join(home, '.dsh', 'second-engine', 'consults.jsonl')
  await fs.mkdir(join(home, '.dsh', 'second-engine'), { recursive: true })
  await fs.writeFile(journalPath, entries.map(entry => `${JSON.stringify(entry)}\n`).join(''))
  consults.push(...entries.slice(-20))
  const all = await consultsForTask(manyTaskId)
  assert.equal(all.length, 25)
  assert.deepEqual(all.map(c => c.id), Array.from({ length: 25 }, (_, i) => `many-${i}`))
})
