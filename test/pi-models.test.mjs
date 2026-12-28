import assert from 'node:assert/strict'
import { mkdtemp, readFile, writeFile } from 'node:fs/promises'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { test } from 'node:test'
import { piProviderConfigError, persistFetchedModels } from '../src/pi-providers.js'
import { redactPiStderr } from '../src/engine/pi-rpc-runtime.js'

test('内置 provider 没有 models entry 时使用 Pi 内置清单', async () => {
  const dir = await mkdtemp(join(tmpdir(), 'pi-models-'))
  const settings = join(dir, 'settings.json'); const models = join(dir, 'models.json')
  await writeFile(settings, JSON.stringify({ defaultProvider: 'anthropic', defaultModel: 'claude-3' }))
  await writeFile(models, JSON.stringify({ providers: {} }))
  assert.equal(piProviderConfigError({ settingsPath: settings, modelsPath: models }), '')
})

test('自定义 provider 显式空 models 被明确拦截', async () => {
  const dir = await mkdtemp(join(tmpdir(), 'pi-models-'))
  const settings = join(dir, 'settings.json'); const models = join(dir, 'models.json')
  await writeFile(settings, JSON.stringify({ defaultProvider: 'localx', defaultModel: 'x' }))
  await writeFile(models, JSON.stringify({ providers: { localx: { models: [] } } }))
  assert.match(piProviderConfigError({ settingsPath: settings, modelsPath: models }), /models 为空/)
})

test('拉取模型写回保留元数据并只补缺失 id', async () => {
  const dir = await mkdtemp(join(tmpdir(), 'pi-models-')); const path = join(dir, 'models.json')
  await writeFile(path, JSON.stringify({ providers: { custom: { name: 'Keep', contextWindow: 123, models: [{ id: 'old', name: 'Old', reasoning: true }] } }, other: 1 }))
  await persistFetchedModels('custom', ['old', 'new'], path)
  const doc = JSON.parse(await readFile(path, 'utf8'))
  assert.equal(doc.other, 1); assert.equal(doc.providers.custom.name, 'Keep'); assert.equal(doc.providers.custom.contextWindow, 123)
  assert.deepEqual(doc.providers.custom.models, [{ id: 'old', name: 'Old', reasoning: true }, { id: 'new' }])
})

test('stderr 脱敏并保留尾部截断语义', () => {
  const secret = 'super-secret-token-123'; const raw = `${'x'.repeat(9000)} token=${secret}`
  const safe = redactPiStderr(raw, [secret]).slice(-8192)
  assert.ok(safe.length <= 8192); assert.equal(safe.includes(secret), false)
  assert.match(redactPiStderr('Unknown provider: z', []), /Unknown provider/)
})
