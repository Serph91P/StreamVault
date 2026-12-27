import { randomUUID } from 'node:crypto'
import { readFile, rename, writeFile } from 'node:fs/promises'
import { setTimeout as delay } from 'node:timers/promises'

// The factory supervisor, not the browser UI, owns the host restart budget.
// Publish complete commands atomically and accept only the unique matching ack.
export async function requestFactoryControl(file, action, timeoutMs) {
  if (!Number.isFinite(timeoutMs) || timeoutMs <= 0) {
    throw new Error('Factory control requires a positive supervisor timeout')
  }
  const request = `${randomUUID()}-${action}`
  const temporary = file + '.next'
  await writeFile(temporary, request)
  await rename(temporary, file)
  const deadline = performance.now() + timeoutMs
  let acknowledged = ''
  while (performance.now() < deadline) {
    try {
      acknowledged = await readFile(file + '.ready', 'utf8')
      if (acknowledged === request) return
    } catch (error) {
      if (error.code !== 'ENOENT') throw error
    }
    await delay(50)
  }
  throw new Error(`Factory control ${action} timed out after ${timeoutMs}ms; requested ${request}, last acknowledgement ${acknowledged || '(none)'}`)
}
