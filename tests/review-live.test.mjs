import assert from 'node:assert/strict'
import { test } from 'node:test'
import { createReviewLiveWriter } from '../src/review-core.js'
import { createRuntime } from '../src/engine/runtime.js'

test('review live writer counts and persists stdout/stderr chunks, rotates, and projects snapshot bytes', () => {
  const files = new Map()
  const streams = []
  const live = { bytes: 0, path: '/review.out.live', rotatedAt: 0 }
  let activityCount = 0
  const writer = createReviewLiveWriter({
    outPath: '/review.out',
    live,
    onActivity: () => {
      activityCount += 1
      runtime.heartbeat()
    },
    rotateBytes: 4,
    streamFactory: (path) => {
      const stream = {
        pending: false,
        destroyed: false,
        write: (buf) => { files.set(path, (files.get(path) ?? Buffer.alloc(0)).length === 0
          ? Buffer.from(buf) : Buffer.concat([files.get(path), Buffer.from(buf)])) },
        end: () => { stream.ended = true },
        on: () => stream,
      }
      streams.push(stream)
      return stream
    },
    rotate: (path) => {
      files.set(`${path}.1`, files.get(path))
      files.delete(path)
    },
    open: () => 1,
  })
  const task = { live }
  const runtime = createRuntime(task, { notify() {}, readProcStartTime() { return null } })

  writer.write(Buffer.from('abc'))
  writer.write(Buffer.from('de'))

  assert.equal(live.bytes, 5)
  assert.equal(live.rotatedAt, 5)
  assert.equal(files.get('/review.out.live.1').toString(), 'abc')
  assert.equal(files.get('/review.out.live').toString(), 'de')
  assert.equal(runtime.snapshot().liveBytes, 5)
  assert.equal(activityCount, 2)
  assert.ok(runtime.snapshot().activityAt > 0)
  assert.equal(streams[0].ended, true)
  writer.end()
})
