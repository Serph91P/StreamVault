import { test } from 'node:test'
import assert from 'node:assert/strict'
import { mkdtemp, readFile, rename, rm, writeFile } from 'node:fs/promises'
import os from 'node:os'
import path from 'node:path'
import { setTimeout as delay } from 'node:timers/promises'
import { requestFactoryControl } from './control.mjs'

test('factory readiness permits a process restart longer than the browser default timeout', async () => {
  const directory = await mkdtemp(path.join(os.tmpdir(), 'pwa-control-'))
  const control = path.join(directory, 'backend-switch')
  try {
    await writeFile(control + '.ready', 'previous-old')
    const restarted = requestFactoryControl(control, 'new', 15_000)
    // The old Playwright predicate timed out at five seconds, before the
    // supervisor's valid terminate/start/readiness window had expired.
    let request
    const deadline = performance.now() + 3_000
    while (!request && performance.now() < deadline) {
      try { request = await readFile(control, 'utf8') }
      catch (error) { if (error.code !== 'ENOENT') throw error }
      if (!request) await delay(10)
    }
    assert.match(request ?? '', /-new$/)
    await delay(5_200)
    await writeFile(control + '.ready.next', request)
    await rename(control + '.ready.next', control + '.ready')
    await restarted
  } finally {
    await rm(directory, { recursive: true, force: true })
  }
})

test('stale readiness is not accepted and missing acknowledgement fails closed', async () => {
  const directory = await mkdtemp(path.join(os.tmpdir(), 'pwa-control-'))
  const control = path.join(directory, 'network-control')
  try {
    await writeFile(control + '.ready', 'old-offline')
    await assert.rejects(requestFactoryControl(control, 'offline', 100),
      /Factory control .* timed out.*old-offline/)
  } finally {
    await rm(directory, { recursive: true, force: true })
  }
})
