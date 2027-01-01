import { flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { createMemoryHistory, createRouter } from 'vue-router'
import SettingsView from '../SettingsView.vue'

vi.mock('@/composables/useNotificationSettings', () => ({
  useNotificationSettings: () => ({ settings: { value: null }, fetchSettings: vi.fn(), updateSettings: vi.fn() }),
}))
vi.mock('@/composables/useRecordingSettings', () => ({
  useRecordingSettings: () => ({ settings: { value: null }, fetchSettings: vi.fn(), updateSettings: vi.fn() }),
}))
vi.mock('@/services/api', () => ({ systemApi: { getVersion: vi.fn() } }))
vi.mock('@/services/recording', () => ({ fetchRecordingSettings: vi.fn() }))
vi.mock('@/components/settings/SettingsPanelHost.vue', () => ({
  default: { template: '<div>Loaded panel</div>' },
}))

describe('SettingsView panel focus', () => {
  const frames = new Map<number, FrameRequestCallback>()
  let frameId = 0
  let wrapper: VueWrapper | undefined

  beforeEach(() => {
    frames.clear()
    vi.stubGlobal('requestAnimationFrame', (callback: FrameRequestCallback) => {
      frames.set(++frameId, callback)
      return frameId
    })
    vi.stubGlobal('cancelAnimationFrame', (id: number) => frames.delete(id))
  })

  afterEach(() => {
    wrapper?.unmount()
    wrapper = undefined
    vi.unstubAllGlobals()
  })

  async function mountSettings() {
    const router = createRouter({
      history: createMemoryHistory(),
      routes: [
        { path: '/settings', component: SettingsView },
        { path: '/system', component: { template: '<button>System action</button>' } },
        { path: '/streamers/manage', component: { template: '<main />' } },
      ],
    })
    await router.push('/settings')
    wrapper = mount({ template: '<router-view />' }, { attachTo: document.body, global: { plugins: [router] } })
    await vi.dynamicImportSettled()
    await flushPromises()
    expect(wrapper.text()).toContain('Loaded panel')
    expect(frames.size).toBe(1)
    return { view: wrapper, router }
  }

  async function renderFocusFrame() {
    for (const [id, frame] of frames) {
      frames.delete(id)
      frame(0)
    }
    await flushPromises()
  }

  it('does not replace focus chosen between the ready render and animation frame', async () => {
    const { view } = await mountSettings()
    const back = view.get<HTMLAnchorElement>('a[href="/system"]').element
    back.focus()
    expect(document.activeElement).toBe(back)
    await renderFocusFrame()
    expect(document.activeElement).toBe(back)
  })

  it('hands off untouched entry and a new section, but not after a later focus choice', async () => {
    const { view } = await mountSettings()
    const region = view.get<HTMLElement>('[aria-label="Twitch-Verbindung – Einstellungen"]').element
    await renderFocusFrame()
    expect(document.activeElement).toBe(region)

    const select = view.get('select[aria-label="Einstellungsbereich wählen"]')
    await select.setValue('notifications')
    await renderFocusFrame()
    const notifications = view.get<HTMLElement>('[aria-label="Benachrichtigungen – Einstellungen"]').element
    expect(document.activeElement).toBe(notifications)

    await select.setValue('twitch')
    expect(frames.size).toBe(1)
    const back = view.get<HTMLAnchorElement>('a[href="/system"]').element
    back.focus()
    await renderFocusFrame()
    expect(document.activeElement).toBe(back)
  })

  it('does not hand off stale focus after navigating out before the frame', async () => {
    const { view, router } = await mountSettings()
    const departedRegion = view.get<HTMLElement>('[aria-label="Twitch-Verbindung – Einstellungen"]').element
    const focus = vi.spyOn(departedRegion, 'focus')
    await router.push('/system')
    await flushPromises()
    const systemAction = view.get<HTMLButtonElement>('button').element
    systemAction.focus()
    await renderFocusFrame()
    expect(focus).not.toHaveBeenCalled()
    expect(document.activeElement).toBe(systemAction)
  })
})
