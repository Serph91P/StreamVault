import { flushPromises, mount } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import CleanupPolicyEditor from '@/components/CleanupPolicyEditor.vue'
import RecordingSettingsPanel from '@/components/settings/RecordingSettingsPanel.vue'
import { useRecordingStore } from '@/stores/recordings'
import { CleanupPolicyType, type CleanupPolicy } from '@/types/recording'

vi.mock('@/composables/useFilenamePresets', () => ({
  useFilenamePresets: () => ({ presets: [], isLoading: false, error: null })
}))

const original = { type: CleanupPolicyType.COUNT, threshold: 10, preserve_favorites: true, preserve_categories: [] }
const draft: CleanupPolicy = { type: CleanupPolicyType.AGE, threshold: 37, preserve_favorites: false, preserve_categories: ['Synthetic'] }
const settings = { enabled: false, filename_template: '{streamer}', default_quality: 'best', use_chapters: true, max_streams_per_streamer: 0, cleanup_policy: original }
const channel = { streamer_id: 7, username: 'synthetic', enabled: false, twitch_auth_priority: 0, use_global_cleanup_policy: false, cleanup_policy: original }
let persisted = structuredClone(settings)
let persistedChannel = structuredClone(channel)
let failure: 'http' | 'network' | 'readback' | null = null
let previewGate: Promise<void> | undefined
let deletionGate: Promise<void> | undefined
let writes: { url: string; body: Record<string, unknown> }[] = []
const wrappers: ReturnType<typeof mount>[] = []

beforeEach(() => {
  setActivePinia(createPinia())
  vi.spyOn(useRecordingStore(), 'bindRealtime').mockReturnValue(() => {})
  persisted = structuredClone(settings)
  persistedChannel = structuredClone(channel)
  writes = []
  failure = null
  previewGate = undefined
  deletionGate = undefined
  vi.stubGlobal('fetch', vi.fn(async (input: string, init?: RequestInit) => {
    const url = String(input)
    if (init?.method === 'POST') {
      const body = init.body ? JSON.parse(String(init.body)) : {}
      writes.push({ url, body })
      if (failure === 'network') throw new TypeError('Failed to fetch')
      if (failure === 'http') return new Response('{}', { status: 500 })
      if (url === '/api/recording/cleanup/7/preview') {
        await previewGate
        return Response.json({ streamer_id: 7, streamer_name: 'synthetic', policy_source: body.policy ? 'draft' : 'saved', would_delete_count: 2 })
      }
      if (/^\/api\/recording\/cleanup\/7(?:\/custom)?$/.test(url)) {
        await deletionGate
        return Response.json({ message: 'Cleaned up 2 recordings', deleted_count: 2, deleted_paths: [] })
      }
      if (url === '/api/recording/settings') persisted = body
      else if (url === '/api/recording/streamers/7/cleanup-policy') persistedChannel = { ...persistedChannel, ...body }
      else throw new Error(`Unexpected write ${url}`)
      return Response.json(persisted)
    }
    if (url === '/api/recording/settings') return Response.json(persisted)
    if (url === '/api/recording/streamers') return failure === 'readback' ? new Response('{}', { status: 500 }) : Response.json([persistedChannel])
    if (url === '/api/categories') return Response.json({ categories: [{ id: 1, name: 'Synthetic' }] })
    if (url === '/api/recording/storage/7') return Response.json({ totalSize: 0, recordingCount: 0, oldestRecording: '', newestRecording: '' })
    throw new Error(`Unexpected request ${url}`)
  }))
})

afterEach(() => {
  wrappers.splice(0).forEach(wrapper => wrapper.unmount())
  document.body.innerHTML = ''
  vi.restoreAllMocks()
  vi.unstubAllGlobals()
})

async function editor(isGlobal: boolean, inPanel = false) {
  const store = useRecordingStore()
  store.settings = structuredClone(settings)
  store.streamerSettings = [structuredClone(channel)]
  const wrapper = inPanel
    ? mount(RecordingSettingsPanel, { attachTo: document.body, attrs: { context: isGlobal ? 'global' : 'channel' }, props: { settings: store.settings, streamerSettings: store.streamerSettings, activeRecordings: [], section: isGlobal ? 'storage' : 'recording' } })
    : mount(CleanupPolicyEditor, { props: { title: 'Synthetic policy', isGlobal, streamerId: isGlobal ? undefined : 7 } })
  wrappers.push(wrapper)
  if (inPanel && !isGlobal) {
    await wrapper.get('.actions-cell button[title]').trigger('click')
  }
  await flushPromises()
  const form = wrapper.getComponent(CleanupPolicyEditor)
  await form.get('select').setValue('age')
  await form.get('input[type="number"]').setValue('37')
  const checks = form.findAll('input[type="checkbox"]')
  await checks[isGlobal ? 0 : 1]!.setValue(false)
  await form.get('select[multiple]').setValue(['Synthetic'])
  return { wrapper, form, store }
}

function expectDraft(form: Awaited<ReturnType<typeof editor>>['form']) {
  expect((form.get('select').element as HTMLSelectElement).value).toBe('age')
  expect((form.get('input[type="number"]').element as HTMLInputElement).value).toBe('37')
  expect((form.findAll('input[type="checkbox"]').at(-1)!.element as HTMLInputElement).checked).toBe(false)
  expect(Array.from((form.get('select[multiple]').element as HTMLSelectElement).selectedOptions, option => option.value)).toEqual(['Synthetic'])
}

function previewButton(form: Awaited<ReturnType<typeof editor>>['form'], source = 'unsaved policy') {
  return form.findAll('button').find(button => button.text() === `Preview ${source}`)!
}

describe.each([true, false])('cleanup persistence isGlobal=%s', isGlobal => {
  it.each(['http', 'network'] as const)('keeps draft/dialog after %s failure, retries and reloads persisted policy', async mode => {
    const { wrapper, form, store } = await editor(isGlobal, true)
    failure = mode
    await form.get('form').trigger('submit')
    await flushPromises()
    expect(form.emitted('saved')).toBeUndefined()
    expect(form.find('.message.success').exists()).toBe(false)
    expect(form.get('.message.error').text()).toMatch(/saving cleanup policy/i)
    expect(form.get('button[type="submit"]').attributes('disabled')).toBeUndefined()
    expect(wrapper.findComponent(CleanupPolicyEditor).exists()).toBe(true)
    expectDraft(form)
    expect(store.settings?.cleanup_policy).toEqual(original)
    expect(store.streamerSettings[0]?.cleanup_policy).toEqual(original)
    expect(persisted.cleanup_policy).toEqual(original)
    expect(persistedChannel.cleanup_policy).toEqual(original)
    failure = null
    await form.get('form').trigger('submit')
    await flushPromises()
    expect(form.emitted('saved')).toEqual([[draft]])
    expect(writes).toHaveLength(2)
    expect(writes[1]?.body).toEqual(writes[0]?.body)
    expect(isGlobal ? persisted.cleanup_policy : persistedChannel.cleanup_policy).toEqual(draft)
    if (!isGlobal) expect(wrapper.findComponent(CleanupPolicyEditor).exists()).toBe(false)
    await store.fetchSettings()
    await store.fetchStreamerSettings()
    expect(isGlobal ? store.settings?.cleanup_policy : store.streamerSettings[0]?.cleanup_policy).toEqual(draft)
  })

  it.each(['false', 'reject'] as const)('does not emit success when the action returns %s', async mode => {
    const action = vi.spyOn(useRecordingStore(), isGlobal ? 'updateCleanupPolicy' : 'updateStreamerCleanupPolicy')
    if (mode === 'false') action.mockResolvedValue(false)
    else action.mockRejectedValue(new Error('Synthetic rejection'))
    const { form } = await editor(isGlobal)
    await form.get('form').trigger('submit')
    await flushPromises()
    expect(form.emitted('saved')).toBeUndefined()
    expect(form.find('.message.success').exists()).toBe(false)
    expect(form.get('.message.error').text()).toMatch(/saving cleanup policy/i)
    expectDraft(form)
  })
})

it('does not claim channel success or replace state if the post-save readback fails', async () => {
  const { form, store } = await editor(false)
  failure = 'readback'
  await form.get('form').trigger('submit')
  await flushPromises()
  expect(form.emitted('saved')).toBeUndefined()
  expect(form.find('.message.error').exists()).toBe(true)
  expect(store.streamerSettings[0]?.cleanup_policy).toEqual(original)
  expectDraft(form)
})

it('does not claim success without a channel target', async () => {
  const wrapper = mount(CleanupPolicyEditor, { props: { title: 'Missing target', isGlobal: false } })
  wrappers.push(wrapper)
  await flushPromises()
  await wrapper.get('form').trigger('submit')
  await flushPromises()
  expect(wrapper.emitted('saved')).toBeUndefined()
  expect(wrapper.find('.message.error').exists()).toBe(true)
  expect(writes).toHaveLength(0)
})

it('previews the unsaved draft through the preview endpoint and invalidates the result on edit', async () => {
  const { form, store } = await editor(false)
  await previewButton(form).trigger('click')
  await flushPromises()
  expect(writes).toEqual([{ url: '/api/recording/cleanup/7/preview', body: { policy: draft } }])
  expect(form.get('[role="status"]').text()).toMatch(/synthetic.*unsaved.*would delete 2/i)
  expectDraft(form)
  expect(store.streamerSettings[0]?.cleanup_policy).toEqual(original)
  await form.get('input[type="number"]').setValue('38')
  expect(form.find('[role="status"]').exists()).toBe(false)
  expect(writes).toHaveLength(1)
})

it('retains the unsaved draft when preview fails, without posting any deletion', async () => {
  const { form } = await editor(false)
  failure = 'http'
  await previewButton(form).trigger('click')
  await flushPromises()
  expect(form.find('[role="status"]').exists()).toBe(false)
  expect(form.get('.message.error').text()).toMatch(/preview/i)
  expectDraft(form)
  expect(writes).toEqual([{ url: '/api/recording/cleanup/7/preview', body: { policy: draft } }])
})

it('does not send an invalid draft or confirm a different threshold', async () => {
  const confirm = vi.spyOn(window, 'confirm').mockReturnValue(true)
  const { form } = await editor(false)
  await form.get('input[type="number"]').setValue('0')
  await previewButton(form).trigger('click')
  await form.findAll('button').find(button => button.text() === 'Apply Unsaved Policy (Deletes Recordings)')!.trigger('click')
  await flushPromises()
  expect(writes).toEqual([])
  expect(confirm).not.toHaveBeenCalled()
  expect(form.get('.message.error').text()).toMatch(/positive whole number/i)
})

it('does not publish the in-flight preview after an edit, even if the draft is restored', async () => {
  const { form } = await editor(false)
  let release!: () => void
  previewGate = new Promise(resolve => { release = resolve })
  const button = previewButton(form)
  await Promise.all([button.trigger('click'), button.trigger('click')])
  expect(button.attributes('disabled')).toBeDefined()
  await form.get('input[type="number"]').setValue('38')
  await form.get('input[type="number"]').setValue('37')
  release()
  await flushPromises()
  expect(form.find('[role="status"]').exists()).toBe(false)
  expect(button.attributes('disabled')).toBeUndefined()
  expect(writes).toEqual([{ url: '/api/recording/cleanup/7/preview', body: { policy: draft } }])
})

it('uses the saved effective policy explicitly when the draft fields are disabled', async () => {
  const { form } = await editor(false)
  await form.get('input[type="checkbox"]').setValue(true)
  await previewButton(form, 'saved effective policy').trigger('click')
  await flushPromises()
  expect(writes).toEqual([{ url: '/api/recording/cleanup/7/preview', body: {} }])
  expect(form.get('[role="status"]').text()).toMatch(/synthetic.*saved effective policy.*would delete 2/i)
})

it('does not send a second cleanup while the previous editor has a pending deletion', async () => {
  const confirm = vi.spyOn(window, 'confirm').mockReturnValue(true)
  const first = await editor(false)
  let release!: () => void
  deletionGate = new Promise(resolve => { release = resolve })
  const saved = (form: typeof first.form) => form.findAll('button').find(button => button.text() === 'Run Cleanup Now')!
  try {
    await saved(first.form).trigger('click')
    first.wrapper.unmount()
    wrappers.splice(wrappers.indexOf(first.wrapper), 1)
    const reopened = await editor(false)
    const pending = reopened.form.findAll('button').find(button => button.text() === 'Cleaning...')!
    expect(pending.attributes('disabled')).toBeDefined()
    await pending.trigger('click')
    expect(writes.map(item => item.url)).toEqual(['/api/recording/cleanup/7'])
    expect(confirm).toHaveBeenCalledOnce()
  } finally {
    release()
    await flushPromises()
  }
})

it.each([
  ['Run Cleanup Now', '/api/recording/cleanup/7'],
  ['Apply Unsaved Policy (Deletes Recordings)', '/api/recording/cleanup/7/custom'],
])('requires explicit confirmation and sends one deletion on double click: %s', async (action, url) => {
  const confirm = vi.spyOn(window, 'confirm').mockReturnValue(false)
  const { form } = await editor(false)
  const button = form.findAll('button').find(item => item.text() === action)!
  await button.trigger('click')
  expect(writes).toEqual([])
  expect(confirm).toHaveBeenCalledOnce()
  expectDraft(form)
  confirm.mockReturnValue(true)
  await Promise.all([button.trigger('click'), button.trigger('click')])
  await flushPromises()
  expect(confirm).toHaveBeenCalledTimes(2)
  expect(writes.map(item => item.url)).toEqual([url])
})
