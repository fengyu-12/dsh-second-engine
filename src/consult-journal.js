import { constants } from 'node:fs'
import { appendFile, mkdir, open } from 'node:fs/promises'
import { homedir } from 'node:os'
import { join } from 'node:path'
import { CONSULT_KEEP_LIMIT, noteErr } from './core.js'

const dir = join(homedir(), '.dsh', 'second-engine')
const path = join(dir, 'consults.jsonl')
const appendFlags = constants.O_WRONLY | constants.O_APPEND | constants.O_CREAT | constants.O_NOFOLLOW

export const consults = []
let cacheReady
let writes = Promise.resolve()
export const CONSULT_IO_TIMEOUT_MS = 1500

function timeoutError(label, timeoutMs) {
  const error = new Error(`${label} timeout after ${timeoutMs}ms`)
  error.code = 'ETIMEDOUT'
  return error
}

export function withConsultTimeout(promise, timeoutMs, label = 'consult IO') {
  const ms = Math.max(1, Math.floor(Number(timeoutMs) || CONSULT_IO_TIMEOUT_MS))
  let timer
  const timeout = new Promise((_, reject) => {
    timer = setTimeout(() => reject(timeoutError(label, ms)), ms)
    timer.unref?.()
  })
  return Promise.race([Promise.resolve(promise), timeout]).finally(() => {
    if (timer !== undefined) clearTimeout(timer)
  })
}

// The cache is hydrated once. Disk reads stream the journal so the cache stays bounded.
async function* readJournal() {
  let file
  try { file = await open(path, constants.O_RDONLY | constants.O_NOFOLLOW) }
  catch (e) {
    if (e.code === 'ENOENT') return
    throw e
  }
  let invalid = 0
  try {
    for await (const line of file.readLines({ autoClose: false })) {
      if (line.trim() === '') continue
      try {
        const entry = JSON.parse(line)
        if (typeof entry?.id !== 'string' || typeof entry.at !== 'number'
          || !Number.isFinite(new Date(entry.at).getTime())) invalid++
        else yield entry
      } catch (e) {
        if (!(e instanceof SyntaxError)) throw e
        invalid++
      }
    }
  } finally {
    await file.close()
    if (invalid) noteErr('consult-read', `跳过 ${invalid} 条无效的 consult JSONL 记录`)
  }
}

function remember(entry) {
  consults.push(entry)
  if (consults.length > CONSULT_KEEP_LIMIT) consults.shift()
}

export function loadRecentConsults() {
  cacheReady ??= (async () => {
    for await (const entry of readJournal()) remember(entry)
  })().catch(e => noteErr('consult-read', e))
  return cacheReady
}

export function recordConsult(entry) {
  remember(entry)
  // Serialize writes so cursor order matches submission order. An error must not
  // reject the POST or prevent later entries from being appended.
  writes = writes.then(async () => {
    await mkdir(dir, { recursive: true, mode: 0o700 })
    await appendFile(path, `${JSON.stringify(entry)}\n`, { flag: appendFlags, mode: 0o600 })
  }).catch(e => noteErr('consult-append', e))
}

export async function consultsSince(since) {
  const at = /^\d+$/.test(since) ? Number(since) : /^\d{4}-\d{2}-\d{2}T/.test(since) ? Date.parse(since) : NaN
  const byTime = Number.isFinite(at)
  let found = byTime
  const result = []
  await writes
  for await (const entry of readJournal()) {
    if (byTime ? entry.at > at : found) result.push(entry)
    else if (!byTime && entry.id === since) found = true
  }
  return found ? result : null
}

export async function consultsForTask(taskId) {
  const result = []
  const seen = new Set()
  const cacheEntries = []
  const cacheSeen = new Set()
  let timedOut = false
  const rememberMatch = (entry) => {
    if (entry?.taskId !== taskId || seen.has(entry.id)) return
    seen.add(entry.id)
    result.push(entry)
  }
  const rememberCacheMatch = (entry) => {
    if (entry?.taskId !== taskId || cacheSeen.has(entry.id)) return
    cacheSeen.add(entry.id)
    cacheEntries.push(entry)
  }
  // recordConsult remembers before enqueueing the append, so this cache keeps a
  // just-arrived consult visible even if the disk append is slow or stuck.
  for (const entry of consults) rememberCacheMatch(entry)

  // Read and wait for the append concurrently. A stuck append must not prevent
  // already persisted consults from being recovered from the journal.
  const writeWait = withConsultTimeout(writes, CONSULT_IO_TIMEOUT_MS, 'consult append wait')
    .catch(e => {
      if (e?.code === 'ETIMEDOUT') timedOut = true
      noteErr('consult-append-wait', e)
      if (e?.code !== 'ETIMEDOUT') throw e
    })
  const read = (async () => {
    for await (const entry of readJournal()) rememberMatch(entry)
  })()
  const readWait = withConsultTimeout(read, CONSULT_IO_TIMEOUT_MS, 'consult journal read')
    .catch(e => {
      if (e?.code === 'ETIMEDOUT') timedOut = true
      noteErr('consult-read', e)
      if (e?.code !== 'ETIMEDOUT') throw e
    })
  await Promise.all([writeWait, readWait])
  // A consult can arrive while the journal is being read. Add any such entries
  // after the disk pass, preserving journal order whenever the read completed.
  for (const entry of consults) rememberCacheMatch(entry)
  for (const entry of cacheEntries) rememberMatch(entry)
  // Internal marker consumed by finalizeJob for a diagnostic timeout log. It is
  // non-enumerable so callers still receive the historical array shape.
  Object.defineProperty(result, 'timedOut', { value: timedOut, enumerable: false })
  return result
}
