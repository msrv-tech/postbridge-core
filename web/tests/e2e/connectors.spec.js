import { expect, test } from '@playwright/test'
import { readFileSync } from 'node:fs'

// Snapshots generated from the canonical backend projector, never product fixtures.
const ru = JSON.parse(readFileSync(new URL('./fixtures/connectors-ru.json', import.meta.url)))
const io = JSON.parse(readFileSync(new URL('./fixtures/connectors-io.json', import.meta.url)))
const videoEdit = JSON.parse(readFileSync(new URL('./fixtures/video-edit-preview.json', import.meta.url)))
const user = { id: 'connector-review-user', display_name: 'Review user', is_platform_admin: false,
  workspaces: [{ id: 'ws-one', name: 'Studio', role: 'owner' }, { id: 'ws-two', name: 'Shop', role: 'owner' }],
  features: { billing: { enabled: false } }, app_mode: 'saas' }
const observedApiCalls = new WeakMap()
const homeAssetProbes = new WeakMap()
const homeRouteTasks = new WeakMap()

test.afterEach(async ({ page }, testInfo) => {
  const pending = homeRouteTasks.get(page)
  while (pending?.size) await Promise.all([...pending])
  await page.unrouteAll({ behavior: 'wait' })
  const probe = homeAssetProbes.get(page)
  if (probe) expect(probe.fulfilled).toBe(true)
  const calls = observedApiCalls.get(page) || []
  await testInfo.attach('catalog-data-api-calls', { body: Buffer.from(JSON.stringify(calls)), contentType: 'application/json' })
  expect(calls.filter(call => /^\/workspaces\/[^/]+\/connectors(?:\/[^/]+)?$/.test(call.path))).toEqual([])
})

async function mockApi(page, { market = 'ru', locale = market === 'ru' ? 'ru' : 'en', authenticated = false, catalog, personal, delay, workspaceStatus = 200, workspaceHtml = false, freshImport } = {}) {
  const calls = []
  observedApiCalls.set(page, calls)
  await page.addInitScript(({ locale, authenticated }) => {
    localStorage.setItem('postbridge.locale', locale)
    if (authenticated) localStorage.setItem('postbridge_token', 'synthetic-review-session')
  }, { locale, authenticated })
  await page.route('**/*', async route => {
    const request = route.request(), url = new URL(request.url()), path = url.pathname
    if (request.isNavigationRequest()) return route.continue()
    if (!/^\/(?:api\/|workspaces\/|auth\/|me$|assistant\/)/.test(path)) return route.continue()
    calls.push({ method: request.method(), path })
    const json = (body, status = 200) => route.fulfill({ status, contentType: 'application/json', body: JSON.stringify(body) })
    // Human navigation above still serves the SPA. Data fetches must never use it.
    if (/^\/workspaces\/[^/]+\/connectors(?:\/[^/]+)?$/.test(path)) return route.fulfill({ status: 200, contentType: 'text/html', body: '<!doctype html><title>Wrong data API namespace</title>' })
    if (path === '/api/app/runtime-config') return json({ app_mode: 'saas', i18n: { default_locale: locale } })
    if (path === '/api/news') return json({ items: [] })
    if (path === '/me') return json(user)
    if (path === '/auth/providers') return json({ providers: [{ id: 'email', type: 'magic_code' }] })
    if (path === '/auth/magic-link/request') return json({ message: 'Check the test inbox' })
    if (path === '/auth/magic-link/verify') return json({ token: 'synthetic-review-session' })
    if (path === '/api/connectors') return json(catalog || (market === 'ru' ? ru : io))
    const workspace = path.match(/^\/api\/workspaces\/([^/]+)\/connectors$/)?.[1]
    if (workspace) {
      if (delay) await delay(workspace)
      if (workspaceStatus !== 200) return json({ code: 'WORKSPACE_ACCESS_DENIED', message: 'Workspace access denied' }, workspaceStatus)
      if (workspaceHtml) return route.fulfill({ status: 200, contentType: 'text/html', body: '<!doctype html><title>Unexpected upstream HTML</title>' })
      const source = catalog || (market === 'ru' ? ru : io)
      return json({ ...source, workspace_id: workspace, items: source.items.map(item => ({ ...item,
        detail_url: `/workspaces/${workspace}/connectors/${item.id}`,
        personal: personal?.(workspace, item) || { status: 'unknown', scope: item.authorization_scope },
      })) })
    }
    const manifestId = path.match(/^\/api\/external-apps\/([^/]+)\/manifest$/)?.[1]
    if (manifestId) {
      const item = ru.items.find(item => item.id === manifestId) || io.items[0]
      return json({ name: item.display_name, connector: item,
        documentation_url: 'https://example.test/provider-guide',
        ...(item.kind === 'mcp' ? { mcp: { docs_url: '/mcp/docs', server_url: '/mcp' } } : {}),
      })
    }
    if (freshImport && path === '/workspaces/ws-one/external-apps/onec-fresh-extension/drafts') {
      return freshImport({ route, request, json })
    }
    if (path.endsWith('/media/generation-jobs')) return json({ items: [] })
    if (path.endsWith('/videos/capabilities')) return json({ enabled: false })
    if (path.endsWith('/posts')) return json({ items: [], total: 0 })
    return json({})
  })
  return calls
}

function expectWorkspaceCatalogApi(calls, workspaceId) {
  expect(calls).toContainEqual({ method: 'GET', path: `/api/workspaces/${workspaceId}/connectors` })
  expect(calls.filter(call => /^\/workspaces\/[^/]+\/connectors(?:\/[^/]+)?$/.test(call.path))).toEqual([])
}

async function verifyLogos(page, count) {
  await expect(page.locator('[data-connector-id]')).toHaveCount(count)
  const images = page.locator('.connector-card .connector-logo img')
  await expect(images).toHaveCount(count)
  await expect.poll(() => images.evaluateAll(images => images.every(image => image.complete && image.naturalWidth > 0))).toBe(true)
  await expect.poll(() => images.evaluateAll((images, count) => images.length === count && images.every(image => image.alt === '' && getComputedStyle(image).objectFit === 'contain'), count)).toBe(true)
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true)
  await expect(page.locator('main')).not.toContainText(/connectors\.[a-z]+\./)
}

for (const market of ['ru', 'io']) for (const theme of ['dark', 'light']) for (const width of [320, 390, 768, 1280]) {
  test(`${market} ${theme} ${width}: sourced logos and textual readiness on home/catalog`, async ({ page }) => {
    const calls = await mockApi(page, { market })
    const errors = []; page.on('pageerror', error => errors.push(error.message))
    await page.setViewportSize({ width, height: 900 })
    await page.addInitScript(theme => localStorage.setItem('postbridge.theme', theme), theme)
    await page.goto('/home')
    await verifyLogos(page, market === 'ru' ? 4 : 1)
    const placement = await page.evaluate(() => {
      const formats = document.getElementById('formats'), connectors = document.getElementById('connectors')
      return Boolean(formats.compareDocumentPosition(connectors) & Node.DOCUMENT_POSITION_FOLLOWING)
    })
    expect(placement).toBe(true)
    await page.locator('#connectors .connector-catalog-link').click()
    await verifyLogos(page, market === 'ru' ? 9 : 1)
    const planned = page.locator('[data-readiness="planned"]')
    await expect(planned).toHaveCount(market === 'ru' ? 5 : 0)
    for (const card of await planned.all()) await expect(card.getByRole('link')).not.toHaveAccessibleName(/подключить|войти|connect|sign in/i)
    await expect(page.locator('[data-connector-id="chatgpt-mcp"] .connector-protocol')).toContainText('MCP')
    expect(await page.locator('[data-connector-id="chatgpt-mcp"] .connector-protocol img').getAttribute('src')).not.toEqual(await page.locator('[data-connector-id="chatgpt-mcp"] .connector-logo img').getAttribute('src'))
    expect(calls.filter(call => call.method !== 'GET')).toEqual([])
    expect(errors).toEqual([])
  })
}

test('keyboard navigation and planned guides never start installation', async ({ page }) => {
  const calls = await mockApi(page)
  await page.setViewportSize({ width: 390, height: 844 }); await page.goto('/connectors')
  const menu = page.locator('.header-menu-toggle')
  await expect(menu).toHaveAccessibleName('Открыть меню')
  await menu.focus(); await page.keyboard.press('Enter'); await expect(menu).toHaveAttribute('aria-expanded', 'true')
  await page.keyboard.press('Escape'); await expect(menu).toHaveAttribute('aria-expanded', 'false'); await expect(menu).toBeFocused()
  await page.locator('[data-connector-id="ozon-app"] a').focus(); await page.keyboard.press('Enter')
  await expect(page).toHaveURL(/\/connectors\/ozon-app$/)
  await expect(page.locator('main a[href^="/login"]')).toHaveCount(0)
  await expect(page.locator('.connector-detail .connector-actions')).toHaveCount(0)
  expect(calls.filter(call => call.method !== 'GET')).toEqual([])
})

test('typed sign-in resumes the guide, then an authorized workspace is selected explicitly', async ({ page }) => {
  const calls = await mockApi(page)
  await page.goto('/connectors/bitrix24-mcp')
  await page.getByRole('link', { name: 'Войти и выбрать пространство' }).click()
  await expect(page).toHaveURL(/\/login\?connector=bitrix24-mcp$/)
  await page.getByLabel('Email', { exact: true }).fill('review@example.test')
  await page.getByRole('button', { name: 'Получить код', exact: true }).click()
  await page.getByLabel('Код из письма').fill('1234')
  await page.getByRole('button', { name: 'Войти', exact: true }).click()
  await expect(page).toHaveURL(/\/connectors\/bitrix24-mcp\?setup=1$/)
  await page.getByLabel('Рабочее пространство', { exact: true }).selectOption('ws-two')
  await page.getByRole('link', { name: 'Продолжить в этом пространстве' }).click()
  await expect(page).toHaveURL(/\/workspaces\/ws-two\/connectors\/bitrix24-mcp$/)
  await expect(page.getByRole('link', { name: 'Открыть инструкцию подключения' })).toHaveAttribute('href', '/mcp/docs')
  expectWorkspaceCatalogApi(calls, 'ws-two')
  expect(calls.filter(call => call.method !== 'GET').map(call => call.path)).toEqual(['/auth/magic-link/request', '/auth/magic-link/verify'])
})

test('workspace entry, scope, switching and reauth remain separate from product readiness', async ({ page }) => {
  const calls = await mockApi(page, { authenticated: true,
    personal: (workspace, item) => workspace === 'ws-one' && item.id === 'moysklad-app' ? { status: 'needs_login', scope: 'workspace', account_name: 'Studio source' } : { status: 'unknown', scope: item.authorization_scope },
  })
  await page.goto('/')
  await expect(page).toHaveURL(/\/workspaces\/ws-one\/content$/)
  await page.getByRole('link', { name: 'Открыть коннекторы', exact: false }).click()
  await verifyLogos(page, 9)
  const source = page.locator('[data-connector-id="moysklad-app"]')
  await expect(source).toHaveAttribute('data-readiness', 'available')
  await expect(source.locator('.connector-personal')).toContainText('Нужен повторный вход')
  await expect(page.locator('[data-connector-id="bitrix24-mcp"] .connector-personal')).toHaveAttribute('data-connection-scope', 'user_client')
  await page.locator('.workspace-switcher-trigger').click()
  await page.getByRole('button', { name: /Shop/ }).click()
  await expect(page).toHaveURL(/\/workspaces\/ws-two\/connectors$/)
  await expect(source.locator('.connector-personal')).toContainText('Состояние подключения не проверено')
  await expect(page.locator('main')).not.toContainText('Studio source')
  expectWorkspaceCatalogApi(calls, 'ws-one')
  expectWorkspaceCatalogApi(calls, 'ws-two')
  expect(calls.filter(call => call.method !== 'GET')).toEqual([])
})

for (const locale of ['ru', 'en']) for (const width of [390, 1280]) test(`disabled rollout labels ${locale} ${width}: unavailable differs from planned and available`, async ({ page }) => {
  const catalog = structuredClone(ru)
  Object.assign(catalog.items.find(item => item.id === 'moysklad-app'), { public_readiness: 'planned', rollout: 'disabled', setup_mode: 'none', next_action: { kind: 'details', method: 'GET' } })
  const text = locale === 'ru' ? { unavailable: 'Недоступно', planned: 'Планируется', available: 'Доступно', group: 'Пока недоступны', plannedGroup: 'Планируются', future: 'направление развития' }
    : { unavailable: 'Unavailable', planned: 'Planned', available: 'Available', group: 'Currently unavailable', plannedGroup: 'Planned', future: 'planned direction' }
  const calls = await mockApi(page, { locale, authenticated: true, catalog })
  await page.setViewportSize({ width, height: 1000 })
  await page.addInitScript(theme => localStorage.setItem('postbridge.theme', theme), width === 390 ? 'light' : 'dark')
  await page.goto('/connectors')
  await verifyLogos(page, 9)
  const source = page.locator('[data-connector-id="moysklad-app"]')
  await expect(source).toHaveAttribute('data-readiness', 'planned')
  await expect(source).toHaveAttribute('data-rollout', 'disabled')
  await expect(source.locator('.connector-readiness')).toContainText(text.unavailable)
  await expect(source.locator('.connector-readiness')).not.toContainText(text.planned)
  await expect(page.locator('[data-connector-id="yandex-market-source"] .connector-readiness')).toContainText(text.planned)
  await expect(page.locator('[data-connector-id="bitrix24-mcp"] .connector-readiness')).toContainText(text.available)
  await expect(page.locator('#connector-planned-title')).toHaveText(text.group)
  if (process.env.POSTBRIDGE_UI_ARTIFACT_DIR) await page.locator('.public-shell').screenshot({ path: `${process.env.POSTBRIDGE_UI_ARTIFACT_DIR}/disabled-${locale}-${width}.png` })
  await source.getByRole('link').click()
  await expect(page.locator('.connector-detail')).toHaveAttribute('data-rollout', 'disabled')
  await expect(page.locator('.connector-detail')).not.toContainText(text.future)
  await expect(page.locator('.connector-detail .connector-actions')).toHaveCount(0)
  await page.goto('/workspaces/ws-one/connectors')
  await expect(source.locator('.connector-readiness')).toContainText(text.unavailable)
  await expect(source.locator('.connector-personal')).toHaveCount(0)
  await source.getByRole('link').click()
  await expect(page.locator('.connector-detail .connector-actions')).toHaveCount(0)
  expectWorkspaceCatalogApi(calls, 'ws-one')
  for (const item of catalog.items) if (item.rollout === 'disabled') item.rollout = 'not_launched'
  await page.goto('/connectors')
  await expect(page.locator('#connector-planned-title')).toHaveText(text.plannedGroup)
  await expect(source.locator('.connector-readiness')).toContainText(text.planned)
  expect(calls.filter(call => call.method !== 'GET')).toEqual([])
})

test('guest scoped URL opens a public guide, foreign workspace never issues a scoped request', async ({ page }) => {
  const calls = await mockApi(page)
  await page.goto('/workspaces/not-a-member/connectors/chatgpt-mcp')
  await expect(page).toHaveURL(/\/connectors\/chatgpt-mcp$/)
  expect(calls.some(call => /^\/(?:api\/)?workspaces\/not-a-member\//.test(call.path))).toBe(false)
})

test('authenticated foreign workspace never issues a catalog data request', async ({ page }) => {
  const calls = await mockApi(page, { authenticated: true })
  await page.goto('/workspaces/not-a-member/connectors')
  await expect(page).toHaveURL(/\/workspaces\/ws-one\/content$/)
  expect(calls.some(call => /^\/(?:api\/)?workspaces\/not-a-member\//.test(call.path))).toBe(false)
})

test('denied catalog API fails closed in the authorized workspace', async ({ page }) => {
  const calls = await mockApi(page, { authenticated: true, workspaceStatus: 403 })
  await page.goto('/workspaces/ws-one/connectors')
  await expect(page.getByRole('alert')).toContainText('Не удалось загрузить каталог')
  await expect(page.locator('[data-connector-id]')).toHaveCount(0)
  expectWorkspaceCatalogApi(calls, 'ws-one')
  expect(calls.filter(call => call.method !== 'GET')).toEqual([])
})

for (const format of ['legacy-json', 'html']) test(`malformed authorized catalog ${format} never offers setup`, async ({ page }) => {
  const calls = await mockApi(page, { authenticated: true, workspaceHtml: format === 'html',
    catalog: { deployment: 'ru', items: [{ id: 'old-app', implemented: true, status: 'available' }] },
  })
  await page.goto('/workspaces/ws-one/connectors')
  if (format === 'legacy-json') await expect(page.getByRole('alert')).toContainText('Не удалось загрузить каталог')
  else await expect(page.getByText('Для этой установки пока нет доступных коннекторов.')).toBeVisible()
  await expect(page.locator('[data-connector-id]')).toHaveCount(0)
  expectWorkspaceCatalogApi(calls, 'ws-one')
  expect(calls.filter(call => call.method !== 'GET')).toEqual([])
})

test('opening ordinary login clears a stale connector continuation', async ({ page }) => {
  await mockApi(page)
  await page.addInitScript(() => sessionStorage.setItem('postbridge.connector_intent', JSON.stringify({ id: 'bitrix24-mcp', startedAt: Date.now() })))
  await page.goto('/login')
  await expect.poll(() => page.evaluate(() => sessionStorage.getItem('postbridge.connector_intent'))).toBeNull()
})

test('an older backend cannot silently turn technical status into readiness', async ({ page }) => {
  await mockApi(page, { catalog: { deployment: 'ru', items: [{ id: 'old-app', implemented: true, status: 'available' }] } })
  await page.goto('/connectors')
  await expect(page.getByRole('alert')).toContainText('Не удалось загрузить каталог')
  await expect(page.locator('[data-connector-id]')).toHaveCount(0)
})

for (const theme of ['dark', 'light']) for (const width of [320, 390, 768, 1280]) {
  test(`authorized ${theme} ${width}: compact header and catalog fit`, async ({ page }) => {
    await mockApi(page, { authenticated: true })
    await page.setViewportSize({ width, height: 900 })
    await page.addInitScript(theme => localStorage.setItem('postbridge.theme', theme), theme)
    await page.goto('/workspaces/ws-one/connectors')
    await verifyLogos(page, 9)
    if (width <= 768) {
      await expect(page.locator('.header-menu-toggle')).toBeVisible()
      await expect(page.locator('.header-menu-toggle')).toHaveAttribute('aria-expanded', 'false')
    }
    if (process.env.POSTBRIDGE_UI_ARTIFACT_DIR) {
      // Close the existing assistant through its own UI for an unobstructed review capture.
      const minimize = page.getByRole('button', { name: 'Свернуть помощника' })
      if (await minimize.count()) await minimize.click()
      await page.screenshot({ path: `${process.env.POSTBRIDGE_UI_ARTIFACT_DIR}/authorized-${width}-${theme}.png`, fullPage: true })
    }
  })
}

test('late data from a previous workspace cannot overwrite the current catalog', async ({ page }) => {
  let release
  const pending = new Promise(resolve => { release = resolve })
  const calls = await mockApi(page, { authenticated: true, delay: workspace => workspace === 'ws-one' ? pending : undefined,
    personal: (workspace, item) => workspace === 'ws-one' ? { status: 'connected', scope: item.authorization_scope, account_name: 'Previous workspace source' } : { status: 'unknown', scope: item.authorization_scope },
  })
  const oldRequest = page.waitForRequest(request => new URL(request.url()).pathname === '/api/workspaces/ws-one/connectors')
  await page.goto('/workspaces/ws-one/connectors'); await oldRequest
  await page.locator('.workspace-switcher-trigger').click(); await page.getByRole('button', { name: /Shop/ }).click()
  await verifyLogos(page, 9)
  const oldResponse = page.waitForResponse(response => new URL(response.url()).pathname === '/api/workspaces/ws-one/connectors')
  release(); await oldResponse
  await expect(page).toHaveURL(/\/workspaces\/ws-two\/connectors$/)
  await expect(page.locator('main')).not.toContainText('Previous workspace source')
  expectWorkspaceCatalogApi(calls, 'ws-one')
  expectWorkspaceCatalogApi(calls, 'ws-two')
  expect(calls.filter(call => call.method !== 'GET')).toEqual([])
})

test('OAuth return_to takes precedence over a connector continuation', async ({ page }) => {
  await mockApi(page)
  await page.goto('/login?connector=chatgpt-mcp&return_to=' + encodeURIComponent('/oauth/authorize?client_id=approved'))
  await expect.poll(() => page.evaluate(() => sessionStorage.getItem('postbridge.auth_return_to'))).toBe('/oauth/authorize?client_id=approved')
  expect(await page.evaluate(() => sessionStorage.getItem('postbridge.connector_intent'))).toBeNull()
})

test('runtime recognizes the self-host path without switching the SaaS dev server mode', async ({ page }) => {
  await mockApi(page); await page.goto('/connectors')
  expect(await page.evaluate(async () => {
    const runtime = await import('/src/adapters/runtime.js')
    const path = location.pathname
    const hosted = runtime.isSelfhostMode()
    history.replaceState(null, '', '/web/connectors')
    const local = runtime.isSelfhostMode()
    history.replaceState(null, '', path)
    return { hosted, local }
  })).toEqual({ hosted: false, local: true })
})

// Synthetic product descriptors follow the reviewed public-catalog wire. Expected
// regional sets below are independent of the frontend projection implementation.
const homeProviders = [
  ['telegram', 'Telegram', 'direct_publication'], ['facebook', 'Facebook', 'direct_publication'],
  ['instagram', 'Instagram', 'direct_publication'], ['youtube', 'YouTube', 'video_publication'],
  ['tiktok', 'TikTok', 'video_publication'], ['x', 'X', 'direct_publication'],
  ['linkedin', 'LinkedIn', 'direct_publication'], ['bluesky', 'Bluesky', 'direct_publication'],
  ['mastodon', 'Mastodon', 'direct_publication'], ['max', 'MAX', 'direct_publication'],
  ['vk', 'VK', 'direct_publication'], ['zen', 'Dzen', 'rss_import_or_feed'],
  ['rss', 'RSS', 'rss_import_or_feed'], ['postbridge', 'Postbridge', 'internal_source'],
]
const homeExpectedIds = {
  ru: ['telegram', 'youtube', 'tiktok', 'linkedin', 'mastodon', 'max', 'vk', 'zen', 'rss', 'postbridge'],
  io: ['telegram', 'facebook', 'instagram', 'youtube', 'tiktok', 'x', 'linkedin', 'bluesky', 'mastodon', 'vk', 'zen', 'rss', 'postbridge'],
}
function homeCatalog(market) {
  return { items: homeProviders.filter(([id]) => homeExpectedIds[market].includes(id)).map(([id, display_name, presentation_role]) => ({
    id, display_name, presentation_role, status: 'available', detail_path: market === 'io' ? `/platforms/${id}` : null,
  })) }
}


async function mockHomeCatalog(page, { market = 'io', locale = 'en', authenticated = false, catalog = homeCatalog(market), providerStatus = 200, providerBody, waitForCatalog, assetDelayMs = 0 } = {}) {
  const calls = await mockApi(page, { market, locale, authenticated })
  const baseURL = test.info().project.use.baseURL
  const assetProbe = { requested: false, fulfilled: false }
  if (assetDelayMs) homeAssetProbes.set(page, assetProbe)
  const pending = new Set()
  homeRouteTasks.set(page, pending)
  // Keep the actual market hostname in the browser while serving only local
  // test assets; no DNS or production/provider requests are involved.
  await page.route(/^http:\/\/postbridge\.(?:ru|io)\//, async route => {
    const task = (async () => {
      const url = new URL(route.request().url())
      if (/^\/(?:api\/|workspaces\/|auth\/|me$|assistant\/)/.test(url.pathname) && !route.request().isNavigationRequest()) return route.fallback()
      const delayed = assetDelayMs && url.pathname === '/connector-brands/openai.svg'
      if (delayed) {
        assetProbe.requested = true
        await new Promise(resolve => setTimeout(resolve, assetDelayMs))
      }
      const response = await route.fetch({ url: `${baseURL}${url.pathname}${url.search}` })
      await route.fulfill({ response })
      if (delayed) assetProbe.fulfilled = true
    })()
    pending.add(task)
    try {
      return await task
    } finally {
      pending.delete(task)
    }
  })
  const providerRequests = []
  await page.route('**/api/providers', async route => {
    providerRequests.push({ method: route.request().method(), headers: await route.request().allHeaders() })
    if (waitForCatalog) await waitForCatalog
    return route.fulfill({ status: providerStatus, contentType: providerBody === undefined ? 'application/json' : 'text/html', body: providerBody ?? JSON.stringify(catalog) })
  })
  return { calls, providerRequests, assetProbe }
}

test('Home canonical catalog drains a pending local asset handler before page teardown', async ({ page }) => {
  const { assetProbe } = await mockHomeCatalog(page, { assetDelayMs: 1000 })
  const requested = page.waitForRequest('**/connector-brands/openai.svg')
  await page.goto('http://postbridge.io/home', { waitUntil: 'domcontentloaded' })
  await requested
  await expect.poll(() => assetProbe.requested).toBe(true)
  expect(assetProbe.fulfilled).toBe(false)
  // The shared afterEach must finish the real pending proxy handler while the
  // page/request context is still alive, then assert successful fulfillment.
})

async function visibleHomeIds(page) {
  return page.locator('#platforms [data-provider-id]').evaluateAll(cards => cards.map(card => card.dataset.providerId))
}

for (const [market, locale, width] of [['ru', 'ru', 320], ['ru', 'en', 1280], ['io', 'en', 390], ['io', 'ru', 1280]]) {
  test(`Home canonical catalog ${market} ${locale} ${width}: complete roles, links and visible last row`, async ({ page }, testInfo) => {
    const { providerRequests } = await mockHomeCatalog(page, { market, locale })
    const errors = []; page.on('pageerror', error => errors.push(error.message))
    await page.setViewportSize({ width, height: 900 })
    await page.goto(`http://postbridge.${market}/home#platforms`)
    await expect.poll(() => visibleHomeIds(page)).toEqual(homeExpectedIds[market])
    const section = page.locator('#platforms')
    const labels = locale === 'ru' ? ['Публикации', 'Видеопубликации', 'RSS и импорт', 'Внутренний источник'] : ['Publishing', 'Video publishing', 'RSS and import', 'Internal source']
    for (const [id, label] of [['telegram', labels[0]], ['youtube', labels[1]], ['tiktok', labels[1]], ['zen', labels[2]], ['rss', labels[2]], ['postbridge', labels[3]]]) {
      await expect(section.locator(`[data-provider-id="${id}"] .platform-showcase-role`)).toHaveText(label)
    }
    await expect(section.locator('[data-provider-id="zen"] h3')).toHaveText('Dzen')
    const links = section.getByRole('link')
    await expect(links).toHaveCount(market === 'io' ? 13 : 0)
    for (const id of market === 'io' ? homeExpectedIds.io : []) {
      await expect(section.locator(`[data-provider-id="${id}"] a`)).toHaveAttribute('href', `/platforms/${id}`)
    }
    if (market === 'io') {
      await links.first().focus(); await expect(links.first()).toBeFocused()
      await page.keyboard.press('Tab'); await expect(links.nth(1)).toBeFocused()
    }
    const last = section.locator('[data-provider-id="postbridge"]')
    await last.scrollIntoViewIfNeeded(); await expect(last).toBeInViewport()
    expect(await section.locator('[data-provider-id]').evaluateAll(cards => cards.every(card => {
      const r = card.getBoundingClientRect()
      return r.left >= 0 && r.right <= innerWidth && card.scrollWidth <= card.clientWidth
    }))).toBe(true)
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true)
    await expect.poll(() => section.locator('.platform-logo img').evaluateAll(images => images.every(image => image.complete && image.naturalWidth > 0 && image.alt === ''))).toBe(true)
    expect(providerRequests.every(request => request.method === 'GET' && !request.headers.authorization && !request.headers.cookie)).toBe(true)
    expect(errors).toEqual([])
    if (process.env.POSTBRIDGE_HOME_SCREENSHOTS) {
      const path = `${process.env.POSTBRIDGE_HOME_SCREENSHOTS}/home-${market}-${locale}-${width}.png`
      await section.screenshot({ path }); await testInfo.attach('home-platform-catalog', { path, contentType: 'image/png' })
    }
  })
}

for (const authenticated of [false, true]) test(`Home canonical catalog receiver independence ${authenticated ? 'member' : 'guest'} and locale invariance`, async ({ page }) => {
  const { calls } = await mockHomeCatalog(page, { authenticated })
  await page.goto('http://postbridge.io/home')
  await expect.poll(() => visibleHomeIds(page)).toEqual(homeExpectedIds.io)
  // No receiver, credential, or bridge request participates in membership.
  expect(calls.filter(call => /\/(?:channels|bridges|rules)(?:\/|$)/.test(call.path))).toEqual([])
  const language = page.locator('.public-header .language-select select')
  await language.selectOption('ru')
  await expect(page.locator('#platforms [data-provider-id="postbridge"] .platform-showcase-role')).toHaveText('Внутренний источник')
  expect(await visibleHomeIds(page)).toEqual(homeExpectedIds.io)
})

test('Home canonical catalog loading never exposes the legacy shortlist', async ({ page }) => {
  let release
  const waiting = new Promise(resolve => { release = resolve })
  await mockHomeCatalog(page, { waitForCatalog: waiting })
  await page.goto('http://postbridge.io/home')
  await expect(page.locator('#platforms [role="status"]')).toContainText('Loading')
  await expect(page.locator('#platforms .platform-showcase-item')).toHaveCount(0)
  release()
  await expect.poll(() => visibleHomeIds(page)).toEqual(homeExpectedIds.io)
})

for (const [name, failure] of [
  ['HTTP failure', { providerStatus: 503 }],
  ['HTML instead of JSON', { providerBody: '<!doctype html><title>Unavailable</title>' }],
  ['missing catalog', { catalog: {} }],
  ['malformed descriptor', { catalog: { items: [{ id: 'telegram' }] } }],
]) test(`Home canonical catalog ${name} has no legacy fallback`, async ({ page }) => {
  await mockHomeCatalog(page, { ...failure })
  await page.goto('http://postbridge.io/home')
  await expect(page.locator('#platforms [role="status"]')).toHaveText('The platform list is temporarily unavailable.')
  await expect(page.locator('#platforms .platform-showcase-item')).toHaveCount(0)
})

test('Home canonical catalog old wire stays complete with neutral labels and no guessed links', async ({ page }) => {
  const catalog = homeCatalog('io')
  catalog.items.forEach(item => { delete item.presentation_role; delete item.detail_path })
  await mockHomeCatalog(page, { catalog })
  await page.goto('http://postbridge.io/home')
  await expect.poll(() => visibleHomeIds(page)).toEqual(homeExpectedIds.io)
  await expect(page.locator('#platforms a')).toHaveCount(0)
  await expect(page.locator('#platforms .platform-showcase-role').first()).toHaveText('Supported platform')
})

test('Home canonical catalog normalizes aliases, keeps new IDs and rejects unsafe detail paths', async ({ page }) => {
  const catalog = { items: [
    { id: ' twitter ', display_name: 'X', presentation_role: 'direct_publication', detail_path: '/platforms/x' },
    { id: 'x', display_name: 'Duplicate X', presentation_role: 'direct_publication' },
    { id: 'future-provider', display_name: 'Future provider', presentation_role: '__proto__', detail_path: 'https://example.test/platforms/future-provider' },
    { id: 'off-provider', display_name: 'Disabled provider', status: 'disabled' },
    { id: 'private-provider', display_name: 'Private route', detail_path: '/workspaces/private' },
  ] }
  await mockHomeCatalog(page, { catalog })
  await page.goto('http://postbridge.io/home')
  await expect.poll(() => visibleHomeIds(page)).toEqual(['x', 'future-provider', 'private-provider'])
  await expect(page.locator('#platforms a')).toHaveCount(1)
  await expect(page.locator('#platforms [data-provider-id="future-provider"] .platform-showcase-role')).toHaveText('Supported platform')
  await expect(page.locator('#platforms [data-provider-id="future-provider"] .local-brand-fallback')).toHaveCount(1)
})

test('Home canonical catalog information link performs native document navigation', async ({ page }) => {
  await mockHomeCatalog(page)
  let documentNavigation = false
  await page.route('http://postbridge.io/platforms/youtube', route => {
    documentNavigation = route.request().isNavigationRequest()
    return route.fulfill({ contentType: 'text/html', body: '<h1>Local SSR detail fixture</h1>' })
  })
  await page.goto('http://postbridge.io/home')
  await page.locator('#platforms [data-provider-id="youtube"] a').click()
  await expect(page.getByRole('heading', { name: 'Local SSR detail fixture' })).toBeVisible()
  expect(documentNavigation).toBe(true)
})

test('Home canonical catalog public 401 keeps the member session and sends no credentials', async ({ page, context }) => {
  await context.addCookies([{ name: 'private_session', value: 'synthetic-private-cookie', url: 'http://postbridge.io' }])
  const { providerRequests } = await mockHomeCatalog(page, { authenticated: true, providerStatus: 401 })
  await page.goto('http://postbridge.io/home')
  await expect(page.locator('#platforms [role="status"]')).toHaveText('The platform list is temporarily unavailable.')
  expect(await page.evaluate(() => localStorage.getItem('postbridge_token'))).toBe('synthetic-review-session')
  expect(providerRequests.length).toBeGreaterThan(0)
  expect(providerRequests.every(request => !request.headers.authorization && !request.headers.cookie)).toBe(true)
})

if (process.env.POSTBRIDGE_HOME_MODE) test('Home canonical catalog explicit selfhost keeps the existing showcase without provider requests', async ({ page }) => {
  const { providerRequests } = await mockHomeCatalog(page)
  await page.goto(process.env.POSTBRIDGE_HOME_MODE === 'flag-at-root' ? '/home' : '/web/home')
  await expect(page.locator('#platforms .platform-showcase-item h3')).toHaveText(['Telegram', 'LinkedIn', 'X', 'Bluesky', 'Mastodon', 'RSS'])
  await expect(page.locator('#platforms [data-provider-id]')).toHaveCount(0)
  await expect(page.locator('#platforms [role="status"]')).toHaveCount(0)
  await expect(page.locator('#platforms .platform-showcase-role')).toHaveCount(0)
  expect(providerRequests).toEqual([])
})

test('Home canonical catalog build-disabled policy intersects a stale full API catalog', async ({ page }) => {
  const market = process.env.POSTBRIDGE_HOME_PROFILE || 'io'
  const catalog = { items: homeProviders.map(([id, display_name, presentation_role]) => ({ id, display_name, presentation_role, detail_path: market === 'io' ? `/platforms/${id}` : null })) }
  await mockHomeCatalog(page, { market, catalog })
  await page.goto(`http://postbridge.${market}/home`)
  const disabled = new Set(String(process.env.VITE_POSTBRIDGE_DISABLED_PLATFORMS || '').split(',').map(id => id.trim().toLowerCase().replace(/^twitter$/, 'x')))
  await expect.poll(() => visibleHomeIds(page)).toEqual(homeProviders.map(([id]) => id).filter(id => !disabled.has(id)))
})

const pilotWorkspaceApi = '/api/workspaces/ws-one/connectors'
const pilotCatalogPath = '/workspaces/ws-one/connectors'
const wbPilot = 'wildberries-source'
const marketPilot = 'yandex-market-source'
const pilotFixture = (id, connectionIds = [], canConnect = false) => ({ id, can_connect: canConnect, connection_ids: connectionIds })

async function showPilotCatalog(page, privatePilots) {
  await mockApi(page, { authenticated: true, locale: 'en' })
  await page.route('**/api/workspaces/*/connectors', route => {
    const workspace = new URL(route.request().url()).pathname.split('/')[3]
    return route.fulfill({ json: { ...ru, workspace_id: workspace,
      private_pilots: workspace === 'ws-one' ? privatePilots() : [],
    } })
  })
}

function draftResult(id) {
  return { route: `/workspaces/ws-one/content/${id}`, post_reference: { id },
    content_result: { status: 'draft', persisted: true } }
}

async function mockPilotEditor(page, post) {
  await page.route(`**/workspaces/ws-one/posts/${post.id}`, async route => {
    if (route.request().method() === 'PATCH') Object.assign(post, route.request().postDataJSON())
    return route.fulfill({ json: post })
  })
}

for (const locale of ['ru', 'en']) test(`WooCommerce pilot ${locale} localizes the workspace flow and masks both Read credentials`, async ({ page }) => {
  const copy = locale === 'ru' ? {
    url: 'HTTPS-адрес магазина', connect: 'Подключить с ключом Read', search: 'Поиск товара', find: 'Найти товары',
    noProducts: 'Товары не найдены.', failed: 'Не удалось выполнить запрос.', product: 'Товар',
    variation: 'Вариант', price: 'Цена не указана', stock: 'Остаток · 0', create: 'Создать черновик',
    retry: 'Повторить запрос', same: 'Повтор вернул тот же черновик.', photo: 'Фото импортировано',
    open: 'Открыть черновик в редакторе', disconnect: 'Отключить магазин',
  } : {
    url: 'Store HTTPS URL', connect: 'Connect with a Read key', search: 'Search products', find: 'Find products',
    noProducts: 'No products found.', failed: 'The request failed.', product: 'Product',
    variation: 'Variation', price: 'Price unavailable', stock: 'Stock · 0', create: 'Create draft',
    retry: 'Retry request', same: 'The retry returned the same draft.', photo: 'Photo imported',
    open: 'Open draft in editor', disconnect: 'Disconnect store',
  }
  const store = { id: 'woo-fixture', store_url: 'https://store.example.test', status: 'active' }
  const fixture = { store_url: store.store_url, consumer_key: 'fixture-key', consumer_secret: 'fixture-secret' }
  const base = pilotWorkspaceApi + '/woocommerce/connections'
  const connection = base + '/' + store.id
  const post = { id: 'woo-fixture-draft', title: 'Canvas bag', content_md: 'Canvas bag from the storefront', status: 'draft' }
  const writes = []
  let connected = false
  await mockApi(page, { authenticated: true, locale })
  await mockPilotEditor(page, post)
  await page.route('**/woocommerce/connections**', async route => {
    const request = route.request()
    const { pathname, searchParams } = new URL(request.url())
    if (pathname === base && request.method() === 'GET') return route.fulfill({ json: { items: connected ? [store] : [] } })
    if (pathname === base && request.method() === 'POST') {
      expect(request.postDataJSON()).toEqual(fixture)
      connected = true
      return route.fulfill({ json: store, status: 201 })
    }
    if (pathname === connection + '/products') {
      switch (searchParams.get('search')) {
        case 'missing': return route.fulfill({ json: { items: [] } })
        case 'offline': return route.abort('failed')
        case 'refused': return route.fulfill({ status: 403, json: { code: 'WOO_READ_REFUSED' } })
        default: return route.fulfill({ json: { items: [{ id: '42', type: 'variable', name: post.title }] } })
      }
    }
    if (pathname === connection + '/products/42/variations') {
      return route.fulfill({ json: { items: [{ id: '42:101', name: 'Large' }] } })
    }
    if (pathname === connection + '/selection/42%3A101') {
      return route.fulfill({ json: { id: '42:101', name: 'Canvas bag · Large', price: null, stock: { quantity: 0 } } })
    }
    if (pathname === connection + '/drafts' && request.method() === 'POST') {
      writes.push(request.postDataJSON())
      return route.fulfill({ json: { ...draftResult(post.id), photo_status: 'imported' } })
    }
    if (pathname === connection && request.method() === 'DELETE') {
      connected = false
      return route.fulfill({ json: { status: 'revoked' } })
    }
    return route.fulfill({ status: 403, json: { code: 'ACCESS_DENIED' } })
  })

  await page.goto(pilotCatalogPath)
  const pilot = page.getByRole('region', { name: 'WooCommerce' })
  await expect(pilot.getByRole('heading', { name: 'WooCommerce' })).toBeVisible()
  await pilot.getByLabel(copy.url).fill(fixture.store_url)
  const key = pilot.getByLabel('Consumer Key')
  const secret = pilot.getByLabel('Consumer Secret')
  await expect(key).toHaveAttribute('type', 'password')
  await expect(secret).toHaveAttribute('type', 'password')
  await key.fill(fixture.consumer_key)
  await secret.fill(fixture.consumer_secret)
  await pilot.getByRole('button', { name: copy.connect }).click()
  await expect(pilot.getByText(store.store_url)).toBeVisible()
  await expect(key).toHaveCount(0)
  await expect(secret).toHaveCount(0)
  const search = async text => {
    await pilot.getByLabel(copy.search).fill(text)
    await pilot.getByRole('button', { name: copy.find }).click()
  }
  const status = pilot.getByRole('status')
  await search('missing')
  await expect(status).toHaveText(copy.noProducts)
  await search('offline')
  await expect(status).toHaveText(copy.failed)
  await search('refused')
  await expect(status).toHaveText('WOO_READ_REFUSED')
  await search('bag')
  await pilot.getByRole('combobox', { name: copy.product, exact: true }).selectOption('42')
  await pilot.getByRole('combobox', { name: copy.variation, exact: true }).selectOption('42:101')
  await expect(pilot.getByText(copy.price, { exact: true })).toBeVisible()
  await expect(pilot.getByText(copy.stock, { exact: true })).toBeVisible()
  await pilot.getByRole('button', { name: copy.create }).click()
  await expect(pilot.getByText(copy.photo)).toBeVisible()
  await pilot.getByRole('button', { name: copy.retry }).click()
  await expect(status).toHaveText(copy.same)
  expect(writes).toEqual([
    { product_id: '42:101', idempotency_key: expect.any(String) },
    writes[0],
  ])
  await pilot.getByRole('link', { name: copy.open }).click()
  await expect(page).toHaveURL(draftResult(post.id).route)
  await expect(page.locator('.w-md-editor textarea').first()).toHaveValue(post.content_md)
  await page.goBack()
  await pilot.getByRole('button', { name: copy.disconnect }).click()
  await expect(pilot.getByLabel(copy.url)).toBeVisible()
  await expect(key).toHaveValue('')
  await expect(secret).toHaveValue('')
  expect(await page.evaluate(() => JSON.stringify([localStorage, sessionStorage]))).not.toContain(fixture.consumer_secret)
})

test('private pilot WB picks an exact size, reviews verified price, retries a single draft and returns from the editor', async ({ page }) => {
  const connectionId = 'wb-test-33'
  await showPilotCatalog(page, () => [pilotFixture(wbPilot, [connectionId])])
  await page.setViewportSize({ width: 390, height: 844 })
  const base = '/workspaces/ws-one/wildberries/connections/' + connectionId
  const result = draftResult('wb-draft-test')
  const requests = { preview: 0, prepare: [], apply: [], writes: 0 }
  let previewLimit = true
  let pending = true
  const draft = { id: 'wb-draft-test', title: 'Canvas shoes', content_md: '', status: 'draft' }
  await mockPilotEditor(page, draft)
  await page.route('**/wildberries/connections/**', async route => {
    const request = route.request()
    const url = new URL(request.url())
    const path = url.pathname
    if (path === base) return route.fulfill({ json: { id: connectionId, name: 'Shoe shop', status: 'connected', version: 3 } })
    if (path === base + '/products/531/sizes') return route.fulfill({ json: { items: [{ size_id: 12, label: 'S' }, { size_id: 781, label: 'M' }] } })
    if (path === base + '/products/531') {
      expect(url.searchParams.get('size_id')).toBe('781')
      requests.preview += 1
      if (previewLimit) {
        previewLimit = false
        return route.fulfill({ status: 429, json: { code: 'WB_RATE_LIMITED' } })
      }
      return route.fulfill({ json: { size_id: 781, price_status: 'reported', product: {
        product_id: '531', title: 'Canvas shoes', description: 'Inspected material', price: { amount: '0', currency: 'RUB' },
      } } })
    }
    if (path === base + '/products/531/draft-review') {
      requests.prepare.push(request.postDataJSON())
      return route.fulfill({ json: {
        card: { id: '261', status: 'proposed', summary: { text: 'Size 781 · 13.75 RUB' } },
        source: { article: '531', size_id: 781, price_status: 'reported', price: { amount: '13.75', currency: 'RUB' } },
      } })
    }
    if (path === base + '/draft-reviews/261/apply') {
      requests.apply.push(path)
      if (pending) {
        pending = false
        requests.writes += 1
        draft.content_md = 'Size 781 · 13.75 RUB'
        return route.abort('failed')
      }
      return route.fulfill({ json: result })
    }
    return route.fulfill({ status: 500, json: { code: 'UNEXPECTED_TEST_ROUTE' } })
  })

  await page.goto(pilotCatalogPath)
  await page.getByRole('region', { name: 'Private pilots' }).getByRole('link', { name: 'Wildberries', exact: true }).click()
  await page.getByLabel('WB article').fill('531')
  await page.getByRole('button', { name: 'Find sizes' }).click()
  await page.getByLabel('WB size').selectOption('781')
  await page.getByRole('button', { name: 'Preview product' }).click()
  await expect(page.getByRole('alert')).toContainText('rate limit')
  await page.getByRole('button', { name: 'Preview product' }).click()
  await expect(page.getByText('Price: 0 RUB', { exact: true })).toBeVisible()
  await page.getByRole('button', { name: 'Prepare draft' }).click()
  await expect(page.getByText('Price: 13.75 RUB', { exact: true })).toBeVisible()
  await expect(page.getByText('Size 781 · 13.75 RUB', { exact: true })).toBeVisible()
  expect(requests.writes).toBe(0)
  await page.getByRole('button', { name: 'Confirm draft creation' }).click()
  await expect(page.getByRole('alert')).toContainText('Try again')
  await page.reload()
  await page.getByRole('button', { name: 'Retry confirmation' }).click()
  await expect(page).toHaveURL(result.route)
  const editor = page.locator('.w-md-editor textarea').first()
  await expect(editor).toHaveValue('Size 781 · 13.75 RUB')
  await page.getByRole('button', { name: 'Hide assistant' }).click()
  await editor.fill('Reviewed copy for size 781')
  await page.getByRole('button', { name: 'Save draft', exact: true }).click()
  await expect.poll(() => draft.content_md).toBe('Reviewed copy for size 781')
  await page.goto(pilotCatalogPath + '/' + wbPilot)
  await expect(page.getByRole('link', { name: 'Open draft' })).toHaveAttribute('href', result.route)
  await page.getByRole('link', { name: 'Open draft' }).click()
  await expect(editor).toHaveValue('Reviewed copy for size 781')
  await page.goBack()
  await expect(page.getByRole('link', { name: 'Open draft' })).toBeVisible()
  expect(requests.prepare).toEqual([{ size_id: 781 }])
  expect(requests.apply).toEqual([base + '/draft-reviews/261/apply', base + '/draft-reviews/261/apply'])
  expect(requests.preview).toBe(2)
  expect(requests.writes).toBe(1)
})

test('private pilot Market connects, reads an exact offer, safely retries a draft and revokes access', async ({ page }) => {
  const connection = { id: 'market-test-66', account_name: 'Toy store', status: 'connected', campaign_id: '77529' }
  let connected = false
  const requests = []
  const result = draftResult('market-draft-test')
  const base = pilotWorkspaceApi + '/yandex-market/connections'
  const offerId = 'toy & blue/92'
  let saved = false
  await showPilotCatalog(page, () => [pilotFixture(marketPilot, connected ? [connection.id] : [], true)])
  await mockPilotEditor(page, { id: 'market-draft-test', title: 'Toy car', content_md: 'Supplier draft', status: 'draft' })
  await page.route('**/yandex-market/connections**', async route => {
    const request = route.request()
    const url = new URL(request.url())
    const path = url.pathname
    if (path === base && request.method() === 'POST') {
      expect(request.postDataJSON()).toEqual({ campaign_id: '77529', api_key: 'synthetic-market-key' })
      connected = true
      return route.fulfill({ status: 201, json: connection })
    }
    if (path === base + '/' + connection.id && request.method() === 'DELETE') {
      connection.status = 'revoked'
      return route.fulfill({ json: { status: 'revoked' } })
    }
    if (path === base + '/' + connection.id) return route.fulfill({ json: connection })
    if (path.endsWith('/offer')) {
      expect(url.searchParams.get('offer_id')).toBe(offerId)
      return route.fulfill({ json: { id: offerId, name: 'Toy car', description: 'Blue metal body', prices: [{ amount: '112.65', currency: 'RUB' }] } })
    }
    if (path.endsWith('/drafts')) {
      requests.push(request.postDataJSON())
      if (!saved) {
        saved = true
        return route.fulfill({ json: { ...result, route: '/workspaces/ws-two/content/foreign' } })
      }
      return route.fulfill({ json: { ...result, idempotent_replay: true } })
    }
    return route.fulfill({ status: 500, json: { code: 'UNEXPECTED_TEST_ROUTE' } })
  })
  await page.goto(pilotCatalogPath + '/' + marketPilot)
  await page.getByLabel('Campaign ID').fill('77529')
  await page.getByLabel('Read-only API key').fill('synthetic-market-key')
  await page.getByRole('button', { name: 'Connect store' }).click()
  await page.getByLabel('Seller offer ID', { exact: true }).fill(offerId)
  await page.getByRole('button', { name: 'Preview product' }).click()
  await expect(page.getByText('Price: 112.65 RUB')).toBeVisible()
  expect(requests).toHaveLength(0)
  await page.getByRole('button', { name: 'Confirm draft creation' }).click()
  await expect(page.getByRole('alert')).toBeVisible()
  await expect(page).toHaveURL(pilotCatalogPath + '/' + marketPilot)
  await page.reload()
  await page.getByRole('button', { name: 'Retry confirmation' }).click()
  await expect(page).toHaveURL(result.route)
  await page.goBack()
  await expect(page.getByRole('link', { name: 'Open draft' })).toHaveAttribute('href', result.route)
  await page.getByRole('button', { name: 'Disconnect store' }).click()
  await expect(page.getByText('Disconnect access to this store?')).toBeVisible()
  await page.getByRole('button', { name: 'Disconnect store' }).click()
  await expect(page.getByText('Toy store · Disconnected')).toBeVisible()
  await expect(page.getByLabel('Seller offer ID', { exact: true })).toHaveCount(0)
  expect(requests).toHaveLength(2)
  expect(requests[0]).toEqual({ offer_id: offerId, idempotency_key: expect.any(String) })
  expect(requests[1]).toEqual(requests[0])
  expect(await page.evaluate(() => JSON.stringify(sessionStorage))).not.toContain('synthetic-market-key')
})

test('private pilot is hidden without explicit access and refused status hides supplier actions', async ({ page }) => {
  let allowed = false
  await showPilotCatalog(page, () => allowed ? [pilotFixture(wbPilot, ['synthetic-denied'], true)] : [])
  const pilotDetail = pilotCatalogPath + '/' + wbPilot
  const statusPath = '/workspaces/ws-one/wildberries/connections/synthetic-denied'
  const statusRead = { method: 'GET', path: statusPath }
  const reads = []
  await page.route(/\/wildberries(?:\/|$)/, route => {
    const request = route.request()
    const { pathname, search } = new URL(request.url())
    reads.push({ method: request.method(), path: pathname + search })
    return route.fulfill({ status: 403, json: { code: 'WB_ACCESS_DENIED' } })
  })
  const deniedStatus = () => page.waitForResponse(response => response.status() === 403
    && response.request().method() === 'GET' && new URL(response.url()).pathname === statusPath)
  await page.goto(pilotDetail)
  await expect(page).toHaveURL(pilotDetail)
  await expect(page.locator('[data-connector-detail]')).toBeVisible()
  await expect(page.getByRole('heading', { name: 'Private pilots' })).toHaveCount(0)
  expect(reads).toEqual([])
  allowed = true
  await page.goto('/connectors/' + wbPilot)
  await expect(page.locator('[data-connector-detail]')).toBeVisible()
  await expect(page.getByRole('heading', { name: 'Private pilots' })).toHaveCount(0)
  await page.goto('/workspaces/ws-two/connectors/' + wbPilot)
  await expect(page).toHaveURL('/workspaces/ws-two/connectors/' + wbPilot)
  await expect(page.locator('[data-connector-detail]')).toBeVisible()
  await expect(page.getByRole('heading', { name: 'Private pilots' })).toHaveCount(0)
  expect(reads).toEqual([])
  await Promise.all([deniedStatus(), page.goto(pilotDetail)])
  await expect(page).toHaveURL(pilotDetail)
  await expect(page.getByRole('alert')).toContainText('connection is unavailable')
  await expect(page.getByLabel('WB article')).toHaveCount(0)
  await expect(page.getByRole('button', { name: 'Connect store' })).toHaveCount(0)
  expect(reads).toEqual([statusRead])
  await Promise.all([deniedStatus(), page.getByRole('button', { name: 'Check connection' }).click()])
  await expect(page.getByRole('alert')).toContainText('connection is unavailable')
  expect(reads).toEqual([statusRead, statusRead])
})

const marketerBase = (provider, connection, workspace = 'ws-one') =>
  `/api/workspaces/${workspace}/commerce-marketer/${provider}/connections/${connection}`

const marketerProfile = (provider, connection_id, capabilities = ['get_products']) => ({
  provider, connection_id, display_name: provider, capabilities,
})

test('commerce marketer Woo selects an exact variant, retains a draft and verifies a lost schedule acknowledgement', async ({ page }) => {
  await mockApi(page, { authenticated: true, locale: 'en' })
  await page.setViewportSize({ width: 390, height: 950 })
  const native = pilotWorkspaceApi + '/woocommerce/connections'
  const base = marketerBase('woocommerce', 'woo-test')
  const result = draftResult('marketer-woo-draft')
  const post = { id: 'marketer-woo-draft', title: 'Canvas shoes', content_md: 'Canvas shoes, blue', status: 'draft' }
  const history = { conversation_id: null, messages: [] }
  const conversationId = 'woo-thread-1'
  const turns = []
  const writes = []
  let scheduleApplied = false
  const time = '2026-12-01T16:00:00+03:00'
  await mockPilotEditor(page, post)
  await page.route(`**${native}**`, route => {
    const url = new URL(route.request().url())
    if (url.pathname === native) return route.fulfill({ json: { items: [
      { id: 'woo-test', status: 'active', store_url: 'Studio Store' },
      { id: 'woo-second', status: 'active', store_url: 'Second Store' },
      { id: 'woo-denied', status: 'active', store_url: 'Denied Store' },
    ] } })
    if (url.pathname === native + '/woo-test/products') {
      expect(url.searchParams.get('search')).toBe('Canvas')
      return route.fulfill({ json: { items: [{ id: '531', name: 'Canvas shoes', type: 'variable' }] } })
    }
    if (url.pathname === native + '/woo-test/products/531/variations') return route.fulfill({ json: { items: [
      { id: '531:781', name: 'Canvas shoes', variation_id: '781', attributes: [{ option: 'Blue' }] },
    ] } })
    expect(url.pathname).toBe(native + '/woo-test/selection/531%3A781')
    return route.fulfill({ json: { id: '531:781', name: 'Canvas shoes', variation_id: '781', attributes: [{ option: 'Blue' }],
      price: { status: 'reported', amount: '0', currency: 'RUB' }, stock: { status: 'unavailable', quantity: null } } })
  })
  await page.route('**/commerce-marketer/woocommerce/**', async route => {
    const request = route.request()
    const url = new URL(request.url())
    if (url.pathname === marketerBase('woocommerce', 'woo-denied')) return route.fulfill({ status: 403, json: {} })
    const second = marketerBase('woocommerce', 'woo-second')
    if (url.pathname === second || url.pathname === base) {
      return route.fulfill({ json: marketerProfile('woocommerce', url.pathname.split('/').at(-1)) })
    }
    if (url.pathname === second + '/chat/history') return route.fulfill({ json: { conversation_id: 'woo-thread-2',
      messages: [{ role: 'assistant', message: 'Second store only' }] } })
    if (url.pathname === base + '/chat/history') return route.fulfill({ json: history })
    if (url.pathname === base + '/actions/318/apply') {
      expect(request.method()).toBe('POST')
      writes.push('318')
      scheduleApplied = true
      const card = history.messages.at(-1)
      card.video_action.status = 'applied'
      Object.assign(card, { ...result, content_result: { ...result.content_result, scheduled_publish_at: time } })
      return route.abort('failed')
    }
    expect(url.pathname).toBe(base + '/chat')
    expect(request.method()).toBe('POST')
    const turn = request.postDataJSON()
    const first = turns.find(row => row.request_key === turn.request_key)
    turns.push(turn)
    if (first) {
      expect(turn).toEqual(first)
      return route.fulfill({ json: history.messages[1] })
    }
    const reply = { conversation_id: conversationId, message: 'Ready' }
    if (turn.question === 'Draft copy') Object.assign(reply, result)
    if (turn.question === 'Make the same draft shorter') {
      Object.assign(post, { content_md: 'Blue canvas' })
      Object.assign(reply, { ...result, message: 'Shortened', content_result: { ...result.content_result, operation: 'update' } })
    }
    if (turn.question === 'Schedule the draft') Object.assign(reply, { message: 'Review the schedule',
      video_action: { id: '318', kind: 'postbridge_action', status: 'proposed', summary: {
        operation: 'schedule_post', text: post.content_md, requires_confirmation: true, scheduled_publish_at: time,
        destinations: [{ bridge_id: 'demo-bridge', platform: 'telegram', title: 'Studio channel' }],
      } },
    })
    history.conversation_id = conversationId
    history.messages.push({ role: 'user', message: turn.question }, { ...reply, role: 'assistant' })
    return turn.question === 'Draft copy' ? route.abort('failed') : route.fulfill({ json: reply })
  })

  await page.goto(pilotCatalogPath)
  await page.getByRole('region', { name: 'AI marketer' }).getByRole('link', { name: 'WooCommerce' }).click()
  await expect(page).toHaveURL(pilotCatalogPath + '/woocommerce?assistant=commerce')
  const assistant = page.getByRole('region', { name: 'AI marketer' })
  const store = assistant.getByLabel('Store')
  const conversation = assistant.getByRole('log')
  await expect(store.locator('option')).toHaveText(['Studio Store', 'Second Store'])
  await store.selectOption('woo-second')
  await expect(conversation).toContainText('Second store only')
  await store.selectOption('woo-test')
  await expect(conversation).not.toContainText('Second store only')
  await assistant.getByLabel('Product name or SKU').fill('Canvas')
  await assistant.getByRole('button', { name: 'Find', exact: true }).click()
  await assistant.getByRole('button', { name: 'Choose variant' }).click()
  await expect(assistant.getByText('Canvas shoes · Blue', { exact: true })).toBeVisible()
  await assistant.getByRole('button', { name: 'Select', exact: true }).click()
  const fact = assistant.getByRole('region', { name: 'Selected product' })
  await expect(fact).toContainText('0 RUB')
  await expect(fact).toContainText('Unavailable')
  const send = assistant.getByRole('button', { name: 'Send message' })
  const type = text => assistant.getByLabel('Message', { exact: true }).fill(text)
  await type('Draft copy')
  await send.click()
  await expect(assistant.getByRole('alert')).toContainText('The request failed')
  await send.click()
  await expect(assistant.getByRole('link', { name: 'Open editor' })).toHaveAttribute('href', result.route)
  await type('Make the same draft shorter')
  await send.click()
  await expect(assistant.getByText('Changes saved to the same draft.')).toBeVisible()
  await expect(assistant.getByRole('link', { name: 'Open editor' })).toHaveCount(2)
  await assistant.getByRole('link', { name: 'Open editor' }).last().click()
  await expect(page).toHaveURL(result.route)
  const editor = page.locator('.w-md-editor textarea').first()
  await expect(editor).toHaveValue('Blue canvas')
  await expect(page.getByRole('heading', { name: 'Bridge preview' })).toBeVisible()
  await page.getByRole('button', { name: 'Hide assistant' }).click()
  await editor.fill('Studio reviewed the draft')
  await page.getByRole('button', { name: 'Save draft', exact: true }).click()
  await expect.poll(() => post.content_md).toBe('Studio reviewed the draft')
  await expect(page).toHaveURL(pilotCatalogPath + '/woocommerce?assistant=commerce&store=woo-test')
  await expect(assistant.getByRole('link', { name: 'Open editor' }).first()).toHaveAttribute('href', result.route)
  await type('Schedule the draft')
  await send.click()
  const review = assistant.getByRole('region', { name: 'Schedule publication' })
  await expect(review).toContainText('Studio channel')
  await expect(review).toContainText(time)
  await expect(review).toContainText('Studio reviewed the draft')
  expect(scheduleApplied).toBe(false)
  await review.getByRole('button', { name: 'Confirm schedule' }).click()
  await expect(assistant.getByRole('alert')).toContainText('The request failed')
  await expect(review.getByRole('button')).toHaveCount(0)
  await page.reload()
  await expect(assistant.getByText('Publication scheduled.')).toBeVisible()
  await expect(review.getByRole('button')).toHaveCount(0)
  expect(writes).toEqual(['318'])
  expect(turns.map(({ request_key, ...turn }) => turn)).toEqual([
    { question: 'Draft copy', conversation_id: null, locale: 'en', product_ids: ['531:781'] },
    { question: 'Draft copy', conversation_id: null, locale: 'en', product_ids: ['531:781'] },
    { question: 'Make the same draft shorter', conversation_id: conversationId, locale: 'en' },
    { question: 'Schedule the draft', conversation_id: conversationId, locale: 'en' },
  ])
  expect(turns[0].request_key).toBe(turns[1].request_key)
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true)
})

test('commerce marketer Market keeps offers and readback scoped to admitted workspaces and hides actions after revoke', async ({ page }) => {
  const connection = 'market-test-23'
  const base = marketerBase('yandex-market', connection)
  const offerId = 'toy & blue/92'
  let revoked = false
  let supplierReads = 0
  const profiles = []
  const chat = []
  await showPilotCatalog(page, () => [pilotFixture(marketPilot, [connection])])
  await page.route('**/commerce-marketer/yandex-market/**', route => {
    const path = new URL(route.request().url()).pathname
    if (path === base) {
      profiles.push(path)
      return route.fulfill({ json: marketerProfile('yandex-market', connection) })
    }
    if (path === base + '/chat/history') return route.fulfill({ json: { conversation_id: 'market-thread-1', messages: [] } })
    expect(path).toBe(base + '/chat')
    chat.push(route.request().postDataJSON())
    return revoked ? route.fulfill({ status: 403, json: { code: 'SOURCE_ACCESS_REVOKED' } })
      : route.fulfill({ json: { conversation_id: 'market-thread-1', message: 'Offer read', ...draftResult('foreign'),
        route: '/workspaces/ws-two/content/foreign' } })
  })
  await page.route(`**${pilotWorkspaceApi}/yandex-market/connections/${connection}/offer?*`, route => {
    supplierReads += 1
    expect(new URL(route.request().url()).searchParams.get('offer_id')).toBe(offerId)
    return route.fulfill({ json: { id: offerId, name: 'Toy car', prices: [{ amount: '112.65', currency: 'RUB' }] } })
  })

  await page.goto('/connectors/' + marketPilot + '?assistant=commerce')
  await expect(page.locator('[data-connector-detail]')).toBeVisible()
  await expect(page.getByRole('region', { name: 'AI marketer' })).toHaveCount(0)
  await page.goto('/workspaces/ws-two/connectors/' + marketPilot + '?assistant=commerce')
  await expect(page.getByRole('alert')).toContainText('This connection is unavailable')
  expect(profiles).toEqual([])
  expect(supplierReads).toBe(0)

  await page.goto(pilotCatalogPath + '/' + marketPilot + '?assistant=commerce&store=other-connection')
  await expect(page.getByRole('alert')).toContainText('This connection is unavailable')
  await expect(page.getByRole('log')).toHaveCount(0)
  expect(profiles).toEqual([base])
  expect(supplierReads).toBe(0)

  await page.goto(pilotCatalogPath)
  await page.getByRole('region', { name: 'AI marketer' }).getByRole('link', { name: 'Yandex Market' }).click()
  const assistant = page.getByRole('region', { name: 'AI marketer' })
  await assistant.getByLabel('Seller offer ID').fill(offerId)
  await assistant.getByRole('button', { name: 'Select', exact: true }).click()
  await expect(assistant.getByRole('region', { name: 'Selected product' })).toContainText('112.65 RUB')
  await expect(assistant.getByRole('region', { name: 'Selected product' })).toContainText('Unavailable')
  await assistant.getByLabel('Message', { exact: true }).fill('Read selected offer')
  await assistant.getByRole('button', { name: 'Send message' }).click()
  await expect(assistant.getByText('Offer read', { exact: true })).toBeVisible()
  await expect(assistant.getByRole('link', { name: 'Open editor' })).toHaveCount(0)
  await assistant.getByRole('button', { name: 'Clear product selection' }).click()
  revoked = true
  await assistant.getByLabel('Message', { exact: true }).fill('Try another product')
  await assistant.getByRole('button', { name: 'Send message' }).click()
  await expect(assistant.getByRole('alert')).toContainText('This connection is unavailable')
  await expect(assistant.getByRole('log')).toHaveCount(0)
  await expect(assistant.getByLabel('Seller offer ID')).toHaveCount(0)
  expect(chat.map(turn => turn.product_ids)).toEqual([[offerId], []])
  expect(supplierReads).toBe(1)
})

test('commerce marketer WB submits the exact size and previews video using read-only result status', async ({ page }) => {
  const connection = 'wb-marketer-42'
  const base = marketerBase('wildberries', connection)
  const product = `/workspaces/ws-one/wildberries/connections/${connection}/products/42`
  const transport = []
  await showPilotCatalog(page, () => [pilotFixture(wbPilot, [connection])])
  await page.route(`**${product}**`, route => {
    const url = new URL(route.request().url())
    if (url.pathname === product + '/sizes') return route.fulfill({ json: { items: [
      { size_id: 101, label: 'Small' }, { size_id: 102, label: 'Large' },
    ] } })
    expect(url.pathname).toBe(product)
    expect(url.searchParams.get('size_id')).toBe('102')
    return route.fulfill({ json: { size_id: 102, price_status: 'reported', product: {
      product_id: '42', title: 'Canvas bag', price: { amount: '189.5', currency: 'RUB' },
    } } })
  })
  await page.route('**/commerce-marketer/wildberries/**', route => {
    const request = route.request()
    const path = new URL(request.url()).pathname
    if (path === base) return route.fulfill({ json: marketerProfile('wildberries', connection,
      ['get_products', 'import_product_images']) })
    if (path === base + '/chat/history') return route.fulfill({ json: { conversation_id: null, messages: [] } })
    transport.push([request.method(), path.slice(base.length)])
    if (path === base + '/chat') {
      expect(request.postDataJSON()).toMatchObject({ question: 'Prepare a product video', product_ids: ['42:102'] })
      return route.fulfill({ json: { conversation_id: 'wb-thread', message: 'Review the video', video_action: {
        id: '416', kind: 'video_generation', status: 'proposed', summary: { brief: 'Canvas bag · Large' },
      } } })
    }
    if (path === base + '/actions/416/apply') return route.fulfill({ json: {
      route: '/workspaces/ws-one/content/videos/wb-video',
      video_update: { project_id: 'wb-video', version: 1, status: 'queued' },
    } })
    expect(path).toBe(base + '/actions/416/result')
    return route.fulfill({ json: { status: 'succeeded', output_url: '/media/wb-video.mp4' } })
  })
  await page.route('**/media/wb-video.mp4', route => route.fulfill({ status: 200, contentType: 'video/mp4', body: '' }))

  await page.goto(pilotCatalogPath)
  await page.getByRole('region', { name: 'AI marketer' }).getByRole('link', { name: 'Wildberries' }).click()
  const assistant = page.getByRole('region', { name: 'AI marketer' })
  await assistant.getByLabel('WB article').fill('42')
  await assistant.getByRole('button', { name: 'Find', exact: true }).click()
  await assistant.getByRole('listitem').filter({ hasText: 'Large' }).getByRole('button', { name: 'Select' }).click()
  await expect(assistant.getByRole('region', { name: 'Selected product' })).toContainText('189.5 RUB')
  await assistant.getByLabel('Message', { exact: true }).fill('Prepare a product video')
  await assistant.getByRole('button', { name: 'Send message' }).click()
  await expect(assistant.getByRole('region', { name: 'Generate a video' })).toContainText('Canvas bag · Large')
  expect(transport).toEqual([['POST', '/chat']])
  await assistant.getByRole('button', { name: 'Confirm action' }).click()
  await expect(assistant.getByRole('link', { name: 'Open result' })).toHaveAttribute('href', '/workspaces/ws-one/content/videos/wb-video')
  await assistant.getByRole('button', { name: 'Check video status' }).click()
  await expect(assistant.locator('video')).toHaveAttribute('src', '/media/wb-video.mp4')
  expect(transport).toEqual([['POST', '/chat'], ['POST', '/actions/416/apply'], ['GET', '/actions/416/result']])
})

for (const outcome of ['lost acknowledgement', 'stale version']) {
  test(`video edit preview in the Russian commerce marketer handles ${outcome}`, async ({ page }, testInfo) => {
    await mockApi(page, { authenticated: true, locale: 'ru' })
    await page.setViewportSize({ width: 390, height: 844 })
    const native = pilotWorkspaceApi + '/woocommerce/connections'
    const connection = 'woo-video-test'
    const base = marketerBase('woocommerce', connection)
    const chat = videoEdit.chat_response
    const projectPath = `/workspaces/ws-one/content/videos/${chat.video_selection.project_id}`
    const writes = []
    let historyReads = 0
    let hasTurn = false
    let applied = false
    await page.route(`**${native}`, route => route.fulfill({ json: { items: [
      { id: connection, status: 'active', store_url: 'Studio Store' },
    ] } }))
    await page.route('**/commerce-marketer/woocommerce/**', route => {
      const request = route.request()
      const url = new URL(request.url())
      if (url.pathname === base) return route.fulfill({ json: marketerProfile('woocommerce', connection) })
      if (url.pathname === base + '/chat/history') {
        historyReads++
        if (!hasTurn) return route.fulfill({ json: { conversation_id: null, messages: [] } })
        return route.fulfill({ json: { conversation_id: chat.conversation_id, messages: [{
          id: 'preview-turn', role: 'assistant', ...chat,
          ...(applied && videoEdit.apply_replay_response),
          video_action: { ...chat.video_action, status: applied ? 'applied' : 'proposed' },
        }] } })
      }
      if (url.pathname === base + '/chat') {
        expect(request.method()).toBe('POST')
        hasTurn = true
        return route.fulfill({ json: chat })
      }
      expect(url.pathname).toBe(base + '/actions/321/apply')
      expect(request.method()).toBe('POST')
      writes.push(url.pathname)
      if (outcome === 'stale version') {
        const { status, code } = videoEdit.stale_apply
        return route.fulfill({ status, json: { code, message: 'Selected video version is stale' } })
      }
      applied = true
      return route.abort('failed')
    })

    await page.goto(pilotCatalogPath + '/woocommerce?assistant=commerce')
    const assistant = page.getByRole('region', { name: 'ИИ-маркетолог' })
    await assistant.getByRole('textbox', { name: 'Сообщение' }).fill('Добавь секунду и эффект сепии во вторую сцену')
    await assistant.getByRole('button', { name: 'Отправить сообщение' }).click()
    const card = assistant.getByRole('region', { name: 'Предпросмотр правок видео' })
    await expect(card).toContainText('Демонстрация товара')
    await expect(card.getByRole('link', { name: 'Выбрана версия 3' })).toHaveAttribute('href', projectPath + '?version=3')
    await expect(card).toContainText('Длительность ролика 12 → 13 с')
    await expect(card.getByText('Сцена 2', { exact: true })).toBeVisible()
    await expect(card.getByText('Без эффекта')).toBeVisible()
    await expect(card.getByText('Сепия')).toBeVisible()
    await expect(card.getByText('Это второй кадр.', { exact: true })).toHaveCount(2)
    expect(await card.evaluate(node => node.scrollWidth <= node.clientWidth)).toBe(true)
    const apply = card.getByRole('button', { name: 'Применить правки' })
    expect(writes).toEqual([])
    await apply.click()
    await expect(apply).toHaveCount(0)
    if (outcome === 'stale version') {
      await expect(card.getByRole('alert')).toContainText('Версия видео изменилась.')
      await expect(card.getByRole('button', { name: 'Проверить результат' })).toHaveCount(0)
      await page.reload()
      await expect(card.getByRole('alert')).toContainText('Версия видео изменилась.')
    } else {
      await expect(card.getByText('Подтверждение применения пока недоступно.')).toBeVisible()
      await card.getByRole('button', { name: 'Проверить результат' }).click()
      const result = card.getByRole('link', { name: 'Открыть версию 4' })
      await expect(result).toHaveAttribute('href', projectPath + '?version=4')
      expect(historyReads).toBe(2)
      await page.screenshot({ path: testInfo.outputPath('commerce-video-edit-reconciled-mobile.png'), fullPage: true })
      await page.reload()
      await expect(result).toHaveAttribute('href', projectPath + '?version=4')
    }
    await expect(apply).toHaveCount(0)
    expect(writes).toEqual([base + '/actions/321/apply'])
  })
}

test('commerce marketer keeps chat locale separate from video language and preserves it on retry', async ({ page }) => {
  await mockApi(page, { authenticated: true, locale: 'en' })
  const native = pilotWorkspaceApi + '/woocommerce/connections'
  const connection = 'woo-locale-fixture'
  const base = marketerBase('woocommerce', connection)
  const turns = []
  const messages = []
  const conversationId = 'localized-video-thread'
  await page.route(`**${native}`, route => route.fulfill({ json: { items: [
    { id: connection, status: 'active', store_url: 'Studio Store' },
  ] } }))
  await page.route('**/commerce-marketer/woocommerce/**', route => {
    const request = route.request()
    const path = new URL(request.url()).pathname
    if (path === base) return route.fulfill({ json: marketerProfile('woocommerce', connection) })
    if (path === base + '/chat/history') {
      return route.fulfill({ json: { conversation_id: messages.length ? conversationId : null, messages } })
    }
    expect(path).toBe(base + '/chat')
    expect(request.method()).toBe('POST')
    const body = request.postDataJSON()
    expect(body).not.toHaveProperty('language')
    expect(body).not.toHaveProperty('voice')
    turns.push(body)
    if (turns.length === 1) return route.abort('failed')

    const first = body.locale === 'en'
    const id = first ? '731' : '732'
    const reply = {
      conversation_id: conversationId,
      message: first ? 'The Russian video is ready for review.' : 'Английское видео готово к проверке.',
      video_action: { id, kind: 'video_generation', status: 'proposed', summary: {
        brief: first ? 'Демонстрация товара' : 'Product demonstration',
        language: first ? 'ru' : 'en',
        voice: first ? 'Kore' : 'Charon',
        narration_enabled: true,
        scenes: [{ caption: first ? 'Откройте каталог' : 'Open the catalogue',
          narration_text: first ? 'Посмотрите наши товары.' : 'Discover our products.' }],
      } },
    }
    messages.push({ role: 'user', message: body.question }, { id, role: 'assistant', ...reply })
    return route.fulfill({ json: reply })
  })

  await page.goto(pilotCatalogPath)
  const catalogMarketer = page.getByRole('region', { name: 'AI marketer' })
  await catalogMarketer.getByRole('link', { name: 'WooCommerce' }).click()
  await expect(page).toHaveURL(pilotCatalogPath + '/woocommerce?assistant=commerce')
  const labels = (locale) => locale === 'en'
    ? { panel: 'AI marketer', field: 'Message', send: 'Send message', card: 'Generate a video' }
    : { panel: 'ИИ-маркетолог', field: 'Сообщение', send: 'Отправить сообщение', card: 'Создание видео' }
  const assistant = (locale) => page.getByRole('region', { name: labels(locale).panel, exact: true })
  const send = (locale) => assistant(locale).getByRole('button', { name: labels(locale).send, exact: true })
  const question = (locale) => assistant(locale).getByRole('textbox', { name: labels(locale).field, exact: true })
  const card = (locale) => assistant(locale).getByRole('region', { name: labels(locale).card, exact: true })

  const firstQuestion = 'Prepare a Russian video with Russian narration and the Kore voice.'
  await question('en').fill(firstQuestion)
  await send('en').click()
  await expect.poll(() => turns.length).toBe(1)
  await expect(assistant('en').getByRole('alert')).toBeVisible()
  expect(turns[0]).toMatchObject({ question: firstQuestion, conversation_id: null, locale: 'en' })

  const language = page.locator('.language-select select').filter({ visible: true }).first()
  await language.selectOption('ru')
  await send('ru').click()
  await expect(assistant('ru').getByText('The Russian video is ready for review.', { exact: true })).toBeVisible()
  expect(turns[1]).toEqual(turns[0])
  await expect(card('ru')).toContainText('Язык: Русский')
  await expect(card('ru')).toContainText('Голос: Kore')
  await expect(card('ru').getByRole('button', { name: 'Подтвердить действие' })).toBeVisible()

  await language.selectOption('en')
  await expect(card('en')).toContainText('Language: Russian')
  await expect(card('en')).toContainText('Voice: Kore')
  await expect(card('en').getByRole('button', { name: 'Confirm action' })).toBeVisible()
  await card('en').getByText('Scenes and materials', { exact: true }).click()
  await expect(card('en')).toContainText('Посмотрите наши товары.')

  await language.selectOption('ru')
  const secondQuestion = 'Подготовь видео на английском с английской озвучкой голосом Charon.'
  await question('ru').fill(secondQuestion)
  await send('ru').click()
  const second = card('ru').filter({ hasText: 'Product demonstration' })
  await expect(assistant('ru').getByText('Английское видео готово к проверке.', { exact: true })).toBeVisible()
  await expect(second).toContainText('Язык: Английский')
  await expect(second).toContainText('Голос: Charon')
  expect(turns[2]).toMatchObject({ question: secondQuestion, conversation_id: conversationId, locale: 'ru' })
  expect(turns[2].request_key).not.toBe(turns[0].request_key)
})

const freshGuide = '/connectors/onec-fresh-extension'
const freshWorkspaceGuide = '/workspaces/ws-one' + freshGuide
const freshAction = '/workspaces/ws-one/external-apps/onec-fresh-extension/drafts'
const freshId = '7297145c-5153-4022-a5c6-d03e404cad47'
const freshRoute = '/workspaces/ws-one/content/' + freshId
const freshFact = {
  version: '1c-fresh-item.v1', request_id: '0daeb58f-eee3-4f4f-91f7-2f485da88ff2',
  item_id: 'product-42', kind: 'product', name: 'Synthetic 1C item',
}

test('1C public guide keeps the planned listing and never checks workspace import', async ({ page }) => {
  const calls = await mockApi(page, { freshImport: ({ json }) => json({ enabled: true }) })
  await page.goto(freshGuide)
  await expect(page.locator('[data-connector-detail="onec-fresh-extension"]')).toHaveAttribute('data-readiness', 'planned')
  await expect(page.getByRole('button', { name: 'Создать черновик' })).toHaveCount(0)
  expect(calls.filter(call => call.path === freshAction)).toEqual([])
})

for (const status of [403, 404, 405]) {
  test(`1C does not show import controls without authenticated capability (${status})`, async ({ page }) => {
    const calls = await mockApi(page, { authenticated: true, locale: 'en', freshImport: ({ json }) => json({}, status) })
    const capability = page.waitForResponse(response => new URL(response.url()).pathname === freshAction)
    await page.goto(freshWorkspaceGuide)
    expect((await capability).status()).toBe(status)
    await expect(page.locator('[data-connector-detail="onec-fresh-extension"]')).toBeVisible()
    await expect(page.getByRole('button', { name: 'Create draft', exact: true })).toHaveCount(0)
    expect(calls.filter(call => call.path === freshAction)).toEqual([{ method: 'GET', path: freshAction }])
  })
}

test('1C upload on mobile validates one export and retries the same draft request', async ({ page }, testInfo) => {
  const writes = []
  await page.setViewportSize({ width: 390, height: 900 })
  await mockApi(page, { authenticated: true, freshImport: ({ route, request, json }) => {
    if (request.method() === 'GET') return json({ enabled: true })
    writes.push(request.postDataJSON())
    if (writes.length === 1) return route.abort('connectionreset')
    return json({ route: freshRoute, post_reference: { id: freshId }, idempotent_replay: true })
  } })
  await page.goto(freshWorkspaceGuide)
  const form = page.getByRole('region', { name: 'Импорт черновика из 1С' })
  const file = form.getByLabel('Файл JSON')
  const json = form.getByLabel('Вставьте JSON')
  const submit = form.getByRole('button', { name: 'Создать черновик', exact: true })
  await file.setInputFiles({ name: 'broken.json', mimeType: 'application/json', buffer: Buffer.from('{') })
  await expect(form.getByRole('alert')).toContainText('Не удалось разобрать JSON')
  await expect(submit).toBeDisabled()
  await file.setInputFiles({ name: 'big.json', mimeType: 'application/json', buffer: Buffer.alloc(65537, 'x') })
  await expect(form.getByRole('alert')).toContainText('превышает 64 КБ')
  await file.setInputFiles({ name: 'items.json', mimeType: 'application/json', buffer: Buffer.from(JSON.stringify([freshFact])) })
  await expect(form.getByRole('alert')).toContainText('Нужен экспорт одной позиции')
  await file.setInputFiles({ name: 'fact.json', mimeType: 'application/json', buffer: Buffer.from('\uFEFF' + JSON.stringify(freshFact)) })
  await expect(json).toHaveValue(JSON.stringify(freshFact))
  expect(writes).toEqual([])
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true)
  await form.screenshot({ path: testInfo.outputPath('mobile-import-ru.png') })
  await submit.click()
  await expect(form.getByRole('alert')).toContainText('Повторите попытку с тем же JSON')
  await expect(json).toHaveValue(JSON.stringify(freshFact))
  await submit.click()
  await expect(page).toHaveURL(new RegExp(freshRoute + '$'))
  expect(writes).toEqual([freshFact, freshFact])
})

test('1C paste handles access revocation and rejects a different workspace route', async ({ page }) => {
  const writes = []
  await mockApi(page, { authenticated: true, locale: 'en', freshImport: ({ request, json }) => {
    if (request.method() === 'GET') return json({ enabled: true })
    writes.push(request.postDataJSON())
    if (writes.length === 1) return json({ route: '/workspaces/ws-two/content/' + freshId, post_reference: { id: freshId } })
    if (writes.length === 2) return json({ code: 'MCP_IDEMPOTENCY_CONFLICT' }, 409)
    return json({}, 403)
  } })
  await page.goto(freshWorkspaceGuide)
  const section = page.getByRole('region', { name: 'Import a draft from 1C' })
  const editor = section.getByLabel('Paste JSON')
  const submit = section.getByRole('button', { name: 'Create draft' })
  await editor.fill(JSON.stringify({ ...freshFact, auto_publish: true }))
  await submit.click()
  await expect(section.getByRole('alert')).toContainText('Use a 1c-fresh-item.v1 export')
  expect(writes).toEqual([])
  await editor.fill(JSON.stringify(freshFact))
  await submit.click()
  await expect(section.getByRole('alert')).toContainText('Retry with the same JSON')
  await expect(page).toHaveURL(new RegExp(freshWorkspaceGuide + '$'))
  await submit.click()
  await expect(section.getByRole('alert')).toContainText('already used for different data')
  await submit.click()
  await expect(section.getByRole('alert')).toContainText('You need permission')
  await expect(editor).toHaveCount(0)
  expect(writes).toEqual([freshFact, freshFact, freshFact])
})

test('1C hides the form when availability changes between the check and POST', async ({ page }) => {
  const calls = await mockApi(page, { authenticated: true, locale: 'en',
    freshImport: ({ request, json }) => request.method() === 'GET'
      ? json({ enabled: true }) : json({ code: 'ONEC_FRESH_IMPORT_UNAVAILABLE' }, 404),
  })
  await page.goto(freshWorkspaceGuide)
  const section = page.getByRole('region', { name: 'Import a draft from 1C' })
  await section.getByLabel('Paste JSON').fill(JSON.stringify(freshFact))
  await section.getByRole('button', { name: 'Create draft' }).click()
  await expect(section.getByRole('alert')).toContainText('currently unavailable in this workspace')
  await expect(section.getByRole('button', { name: 'Create draft' })).toHaveCount(0)
  expect(calls.filter(call => call.path === freshAction).map(call => call.method)).toEqual(['GET', 'POST'])
})
