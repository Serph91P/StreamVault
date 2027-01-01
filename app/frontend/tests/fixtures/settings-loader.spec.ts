import { expect, test, type Page } from '@playwright/test'
import './recording-a11y'

// Run against isolated MOCK and REAL production artifacts.
// REAL requests below are synthetic HTTP fixtures, not a live installation.
async function installSettingsApi(page: Page) {
  const writes: string[] = []
  await page.route('**/auth/setup', route => route.fulfill({
    json: { setup_required: false, welcome_completed: true },
  }))
  await page.route('**/auth/check', route => route.fulfill({
    json: { authenticated: true, user: { username: 'synthetic-admin' } },
  }))
  await page.route('**/api/**', route => {
    const path = new URL(route.request().url()).pathname
    if (route.request().method() !== 'GET') writes.push(path)
    const arrays = new Set([
      '/api/settings/streamer', '/api/recording/streamers', '/api/recording/active',
      '/api/streamers', '/api/favorites', '/api/keys', '/api/categories', '/api/categories/',
    ])
    const data: Record<string, unknown> = {
      '/api/settings': { notification_url: '', notifications_enabled: true },
      '/api/recording/settings': {
        enabled: true, output_directory: '/recordings', default_quality: 'best', use_chapters: true,
      },
      '/api/notifications/state': { notifications: [], unread_count: 0 },
      '/api/twitch/connection-status': { connected: false, valid: false, expires_at: null },
      '/api/version': { version: 'synthetic-settings-test' },
      '/api/recording/filename-presets': { presets: [] },
      '/api/proxy/list': {
        proxies: [],
        system_config: {
          enable_proxy: true, proxy_health_check_enabled: false,
          proxy_health_check_interval_seconds: 300,
          proxy_max_consecutive_failures: 3, fallback_to_direct_connection: true,
        },
      },
    }
    return route.fulfill({ json: arrays.has(path) ? [] : data[path] ?? {} })
  })
  return writes
}

async function switchSection(page: Page, section: string, name: RegExp) {
  const mobileSelect = page.getByLabel('Einstellungsbereich wählen')
  if (await mobileSelect.isVisible()) await mobileSelect.selectOption(section)
  else await page.getByRole('button', { name }).click()
}

const settingsLoader = /\/assets\/settings-panel-host-loader\.js(?:\?.*)?$/

// Let the view's nextTick and scheduled frame run before checking retained focus.
async function afterFocusFrame(page: Page) {
  await page.evaluate(() => new Promise<void>(resolve => {
    requestAnimationFrame(() => requestAnimationFrame(() => resolve()))
  }))
}

test('Tab to Back to System survives the pending settings import and Enter opens System', async ({ page }) => {
  await installSettingsApi(page)
  let releaseLoader!: () => void
  const gate = new Promise<void>(resolve => { releaseLoader = resolve })
  await page.route(settingsLoader, async route => {
    await gate
    await route.continue()
  })

  try {
    const request = page.waitForRequest(settingsLoader)
    await page.goto('/settings', { waitUntil: 'domcontentloaded' })
    await request
    await expect(page.locator('.panel-load-state')).toBeVisible()
    const back = page.getByRole('link', { name: 'Zurück zum System', exact: true })
    await expect(back).toBeVisible()
    for (let tab = 0; tab < 24 && !await back.evaluate(el => el === document.activeElement); tab++) {
      await page.keyboard.press('Tab')
    }
    await expect(back).toBeFocused()

    releaseLoader()
    await expect(page.getByLabel('Twitch OAuth token')).toBeVisible()
    await afterFocusFrame(page)
    await expect(back).toBeFocused()
    await page.keyboard.press('Enter')
    await expect(page).toHaveURL(/\/system$/)
    await expect(page.getByRole('heading', { name: 'System', exact: true })).toBeVisible()
  } finally {
    releaseLoader()
  }
})

for (const moveFocus of [false, true]) {
  test(`successful settings retry ${moveFocus ? 'respects later focus' : 'focuses the named region'}`, async ({ page }) => {
    await installSettingsApi(page)
    const panelChunk = /\/assets\/SettingsPanelHost-[^/]+\.js(?:\?.*)?$/
    let releaseRetry!: () => void
    const gate = new Promise<void>(resolve => { releaseRetry = resolve })
    await page.route(panelChunk, async route => {
      await gate
      await route.continue()
    })
    await page.route(panelChunk, route => route.fulfill({ status: 503, body: '' }), { times: 1 })

    try {
      await page.goto('/settings?section=notifications')
      const error = page.getByRole('alert').filter({ hasText: 'konnte nicht geladen werden' })
      await expect(error).toBeVisible()
      const request = page.waitForRequest(panelChunk)
      await error.getByRole('button', { name: 'Erneut versuchen' }).press('Enter')
      await request
      const back = page.getByRole('link', { name: 'Zurück zum System', exact: true })
      if (moveFocus) await back.focus()
      releaseRetry()

      await expect(page.getByLabel('URL des Benachrichtigungsdienstes')).toBeVisible()
      await expect(error).toHaveCount(0)
      await afterFocusFrame(page)
      await expect(moveFocus ? back : page.getByRole('region', { name: 'Benachrichtigungen – Einstellungen', exact: true })).toBeFocused()
    } finally {
      releaseRetry()
    }
  })
}

// A real pointer must hit the checkbox, not URL help painted above it.
test('notification URL editing leaves the checkbox reachable by mouse and touch', async ({ page, isMobile }, testInfo) => {
  const writes = await installSettingsApi(page)
  await page.goto('/settings?section=notifications')
  const input = page.getByLabel('URL des Benachrichtigungsdienstes')
  const checkbox = page.getByRole('checkbox', { name: 'Benachrichtigungen aktivieren', exact: true })
  for (const openHelp of [false, true]) {
    if (openHelp) {
      const help = page.locator('summary', { hasText: 'Hilfe zur Benachrichtigungs-URL' })
      if (isMobile) await help.tap()
      else await help.click()
      await expect(page.getByRole('link', { name: 'Apprise-Dokumentation' })).toBeVisible()
    }
    await input.fill(`https://synthetic.invalid/notifications?help=${openHelp}`)
    await checkbox.scrollIntoViewIfNeeded()
    const hit = await checkbox.evaluate(element => {
      const rect = element.getBoundingClientRect()
      const target = document.elementFromPoint(rect.x + rect.width / 2, rect.y + rect.height / 2)
      return { reachable: target === element, target: target?.outerHTML }
    })
    await testInfo.attach(`checkbox-center-hit-help-${openHelp}`, { body: JSON.stringify(hit), contentType: 'application/json' })
    expect.soft(hit.reachable, JSON.stringify(hit)).toBe(true)
    if (isMobile) await checkbox.tap()
    else await checkbox.click()
    await expect(checkbox).toBeChecked({ checked: !openHelp })
  }
  expect(writes).toEqual([])
})

test('notification URL help supports keyboard disclosure, documentation and dismissal without a trap', async ({ page }) => {
  const writes = await installSettingsApi(page)
  await page.goto('/settings?section=notifications')
  const input = page.getByLabel('URL des Benachrichtigungsdienstes')
  const help = page.locator('summary', { hasText: 'Hilfe zur Benachrichtigungs-URL' })
  const link = page.getByRole('link', { name: 'Apprise-Dokumentation' })
  const checkbox = page.getByRole('checkbox', { name: 'Benachrichtigungen aktivieren', exact: true })
  await input.fill('invalid-url')
  await input.press('Tab')
  await expect(help).toBeFocused()
  await expect(input).toHaveAttribute('aria-invalid', 'true')
  await expect(page.getByRole('button', { name: 'Einstellungen speichern', exact: true })).toBeDisabled()
  await help.press('Space')
  await expect(link).toBeVisible()
  await help.press('Tab')
  await expect(link).toBeFocused()
  await expect(link).toHaveAttribute('href', 'https://github.com/caronc/apprise/wiki#notification-services')
  await expect(link).toHaveAttribute('rel', 'noopener noreferrer')
  await page.context().route('https://github.com/caronc/apprise/wiki*', route => route.fulfill({
    contentType: 'text/html', body: '<title>Synthetic documentation navigation</title>',
  }))
  const popupPromise = page.waitForEvent('popup')
  await link.press('Enter')
  const popup = await popupPromise
  await expect(popup).toHaveURL('https://github.com/caronc/apprise/wiki#notification-services')
  await popup.close()
  await link.press('Escape')
  await expect(link).toBeHidden()
  await expect(help).toBeFocused()
  await help.press('Enter')
  await expect(link).toBeVisible()
  await help.press('Space')
  await expect(link).toBeHidden()
  await help.press('Tab')
  await expect(checkbox).toBeFocused()
  await checkbox.press('Space')
  await expect(checkbox).toBeChecked()
  await input.fill('https://synthetic.invalid/notifications')
  await input.press('Tab')
  await expect(input).not.toHaveAttribute('aria-invalid', 'true')
  await expect(page.getByRole('button', { name: 'Einstellungen speichern', exact: true })).toBeEnabled()
  expect(writes).toEqual([])
})

for (const scenario of ['fresh assets', 'a cached loader from the previous deployment', 'an unavailable loader'] as const) {
  test(`Settings load with ${scenario}`, async ({ page }) => {
    const writes = await installSettingsApi(page)
    const pageErrors: string[] = []
    page.on('pageerror', error => pageErrors.push(error.message))
    const staleRequests: string[] = []
    const loaderRequests: string[] = []
    await page.route(settingsLoader, route => {
      const url = new URL(route.request().url())
      loaderRequests.push(url.href)
      if (scenario === 'an unavailable loader') return route.abort('internetdisconnected')
      // Model a browser/proxy cache entry under the old, unversioned asset URL.
      // Its referenced chunk disappeared when the next image was deployed.
      if (scenario === 'a cached loader from the previous deployment' && !url.search) return route.fulfill({
        contentType: 'application/javascript',
        body: "export const loadSettingsPanelHost = () => import('./SettingsPanelHost-previous-deploy.js')",
      })
      return route.continue()
    })
    await page.route('**/assets/SettingsPanelHost-previous-deploy.js*', route => {
      staleRequests.push(route.request().url())
      return route.fulfill({ status: 404, contentType: 'application/javascript', body: '' })
    })

    await page.goto('/settings?section=notifications')
    await expect(page.getByLabel('URL des Benachrichtigungsdienstes')).toBeVisible()
    await expect(page.locator('.panel-load-error')).toHaveCount(0)
    await expect(page.getByRole('region', { name: 'Benachrichtigungen – Einstellungen', exact: true })).toBeFocused()
    await switchSection(page, 'twitch', /^Twitch-Verbindung$/)
    await expect(page.getByLabel('Twitch OAuth token')).toBeVisible()
    await expect(page.getByRole('region', { name: 'Twitch-Verbindung – Einstellungen', exact: true })).toBeFocused()
    await switchSection(page, 'notifications', /^Benachrichtigungen$/)
    await expect(page.getByLabel('URL des Benachrichtigungsdienstes')).toBeVisible()
    await page.reload()
    await expect(page.getByLabel('URL des Benachrichtigungsdienstes')).toBeVisible()
    expect(loaderRequests.length).toBeGreaterThan(0)
    expect(staleRequests).toEqual([])
    expect(writes).toEqual([])
    expect(pageErrors).toEqual([])
  })
}

test('every settings option displays only its own panel in both navigation directions', async ({ page }, testInfo) => {
  const writes = await installSettingsApi(page)
  const pageErrors: string[] = []
  const directiveWarnings: string[] = []
  page.on('pageerror', error => pageErrors.push(error.message))
  page.on('console', message => {
    if (message.text().includes('Runtime directive used on component with non-element root node'))
      directiveWarnings.push(message.text())
  })
  const sections = [
    { id: 'notifications', name: /^Benachrichtigungen$/, marker: () => page.getByLabel('URL des Benachrichtigungsdienstes') },
    { id: 'recording', name: /^Aufnahme$/, marker: () => page.getByRole('heading', { name: 'Globale Aufnahmevorgaben', exact: true }) },
    { id: 'storage', name: /^Speicher und Aufbewahrung$/, marker: () => page.getByRole('heading', { name: 'Speicher und Aufbewahrung', level: 3, exact: true }) },
    { id: 'favorites', name: /^Lieblingsspiele$/, marker: () => page.getByPlaceholder('Search for game...') },
    { id: 'pwa', name: /^App und Mobilgeräte$/, marker: () => page.getByRole('heading', { name: 'Progressive Web App', exact: true }) },
    { id: 'api-keys', name: /^API-Schlüssel$/, marker: () => page.getByRole('button', { name: 'Create API Key', exact: true }) },
    { id: 'proxy', name: /^Proxy-Verwaltung$/, marker: () => page.getByRole('heading', { name: 'Proxy System Status', exact: true }) },
    { id: 'twitch', name: /^Twitch-Verbindung$/, marker: () => page.getByLabel('Twitch OAuth token') },
    { id: 'about', name: /^Über StreamVault$/, marker: () => page.getByText('Automatische Aufzeichnung und Verwaltung von Twitch-Streams.', { exact: true }) },
  ]
  await page.goto('/settings?section=notifications')
  await expect(sections[0].marker()).toBeVisible()
  const options = await page.getByLabel('Einstellungsbereich wählen').locator('option').evaluateAll(elements =>
    elements.map(element => (element as HTMLOptionElement).value))
  expect(options.sort()).toEqual(sections.map(section => section.id).sort())
  const visited: string[] = []
  for (const selected of [...sections, ...sections.toReversed()]) {
    await switchSection(page, selected.id, selected.name)
    await expect(selected.marker()).toBeVisible()
    for (const other of sections) {
      if (other.id !== selected.id) await expect(other.marker(), `${other.id} hidden while ${selected.id} is selected`).toBeHidden()
    }
    visited.push(selected.id)
  }
  await testInfo.attach('visited-settings', { body: JSON.stringify(visited), contentType: 'application/json' })
  await page.screenshot({ path: testInfo.outputPath('settings-correct-panel.png') })
  expect(directiveWarnings).toEqual([])
  expect(pageErrors).toEqual([])
  expect(writes).toEqual([])
})

test('keeps an unsaved notification draft through About without saving it', async ({ page }) => {
  const writes = await installSettingsApi(page)
  const pageErrors: string[] = []
  page.on('pageerror', error => pageErrors.push(error.message))
  await page.goto('/settings?section=notifications')
  const input = page.getByLabel('URL des Benachrichtigungsdienstes')
  const draft = 'https://synthetic.invalid/unsaved-settings-draft'
  await input.fill(draft)
  for (let visit = 0; visit < 3; visit++) {
    await switchSection(page, 'about', /^Über StreamVault$/)
    await expect(page.getByText('Automatische Aufzeichnung und Verwaltung von Twitch-Streams.', { exact: true })).toBeVisible()
    await expect(input).toBeHidden()
    await switchSection(page, 'recording', /^Aufnahme$/)
    await expect(page.getByRole('heading', { name: 'Globale Aufnahmevorgaben', exact: true })).toBeVisible()
    await expect(input).toBeHidden()
    await switchSection(page, 'notifications', /^Benachrichtigungen$/)
    await expect(input).toHaveValue(draft)
  }
  expect(writes).toEqual([])
  expect(pageErrors).toEqual([])
})

test('opens About directly before lazily visiting a settings panel', async ({ page }) => {
  const writes = await installSettingsApi(page)
  const pageErrors: string[] = []
  const hostRequests: string[] = []
  const mediaRequests: string[] = []
  page.on('request', request => {
    const path = new URL(request.url()).pathname
    if (/\/SettingsPanelHost-[^/]+\.js$/.test(path)) hostRequests.push(path)
    if (/\/(hls[.-]|LivePlayerView-|VideoPlayerView-)/.test(path)) mediaRequests.push(path)
  })
  page.on('pageerror', error => pageErrors.push(error.message))
  // Preserve the existing route-level lazy boundary. SettingsView itself
  // preloads its host on mount, including About, to keep panel drafts alive.
  await page.goto('/')
  await expect(page.getByRole('heading', { name: 'Meine Kanäle', exact: true })).toBeVisible()
  expect(hostRequests).toEqual([])
  expect(mediaRequests).toEqual([])
  await page.goto('/settings?section=about')
  await expect(page.getByText('Automatische Aufzeichnung und Verwaltung von Twitch-Streams.', { exact: true })).toBeVisible()
  await expect(page.getByLabel('URL des Benachrichtigungsdienstes')).toHaveCount(0)
  expect(mediaRequests).toEqual([])
  await switchSection(page, 'notifications', /^Benachrichtigungen$/)
  await expect(page.getByLabel('URL des Benachrichtigungsdienstes')).toBeVisible()
  expect(hostRequests.length).toBeGreaterThan(0)
  expect(mediaRequests).toEqual([])
  expect(writes).toEqual([])
  expect(pageErrors).toEqual([])
})

for (const section of ['recording', 'storage']) {
  test(`cold ${section} deep link loads the shared recording stylesheet`, async ({ page }) => {
    const writes = await installSettingsApi(page)
    await page.goto(`/settings?section=${section}`)
    const panel = page.locator('.panel-block:visible').first()
    await expect(panel).toBeVisible()
    await expect(panel).toHaveCSS('padding-top', '20px')
    await expect(panel.locator('.section-icon').first()).toHaveCSS('width', '24px')
    await expect(panel.locator('.section-icon').first()).toHaveCSS('height', '24px')
    expect(writes).toEqual([])
  })
}
