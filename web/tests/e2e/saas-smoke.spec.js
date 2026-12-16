import { expect, test } from '@playwright/test'
import { mkdtemp, readFile, rm } from 'node:fs/promises'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { fileURLToPath } from 'node:url'

const videoEdit = JSON.parse(await readFile(new URL('./fixtures/video-edit-preview.json', import.meta.url), 'utf8'))

const saasUser = {
  id: 'user-1',
  display_name: 'SaaS User',
  email: 'user@example.test',
  is_platform_admin: false,
  current_workspace_id: 'ws-1',
  workspaces: [{ id: 'ws-1', name: 'Acme Workspace', role: 'owner', plan_code: 'pro', subscription_status: 'active', can_manage_billing: true }],
  app_mode: 'saas',
  features: {
    billing: { enabled: true },
    workspaces: { enabled: true },
    multi_tenant: { enabled: true },
    managed_credentials: { enabled: true, mode: 'bff' },
    local_auth: { enabled: false },
    agent: { enabled: true },
    media_generation: { enabled: true },
    review_queue: { enabled: true },
  },
  capabilities: {
    billing: { enabled: true },
    workspaces: { enabled: true },
    multiTenant: { enabled: true },
    managedCredentials: { enabled: true, mode: 'bff' },
    localAuth: { enabled: false },
    agent: { enabled: true },
    mediaGeneration: { enabled: true },
    reviewQueue: { enabled: true },
  },
}

const posts = [
  {
    id: 'post-1',
    title: 'Hosted smoke draft',
    content_md: 'Draft from SaaS BFF.',
    status: 'draft',
    created_at: '2026-05-15T00:00:00Z',
    updated_at: '2026-05-15T00:00:00Z',
  },
]

test('Telegram bot link opens pending channel settings and selects the activated destination', async ({ page }) => {
  await mockSaasBff(page)
  let channel = {
    id: 'telegram-fresh',
    user_id: saasUser.id,
    title: 'New Telegram channel',
    platform: 'telegram',
    platform_channel_id: '-1004256472132',
    status: 'pending',
    can_read: true,
    can_write: false,
  }
  const registry = '**/workspaces/ws-1/channel-registry'
  await page.route(registry, async (route) => {
    const original = {
      id: 'channel-postbridge', platform: 'postbridge', title: 'Postbridge source',
      platform_channel_id: 'pb/ws-1', can_read: true, can_write: false,
    }
    const other = { ...channel, id: 'telegram-other', platform_channel_id: '-1004256472133', status: 'active', can_write: true }
    await route.fulfill({ json: { items: [original, other, channel] } })
  })
  await page.route(`${registry}/telegram-fresh`, async (route) => {
    if (route.request().method() === 'PATCH') {
      const settings = route.request().postDataJSON()
      expect(settings).toMatchObject({ can_read: false, can_write: true })
      channel = { ...channel, ...settings, status: 'active' }
    }
    await route.fulfill({ json: channel })
  })
  await page.addInitScript(() => {
    localStorage.setItem('postbridge_token', 'saas-token')
    localStorage.setItem('postbridge.locale', 'en')
  })
  await page.goto(`/workspaces/ws-1/migrate?channel_id=${channel.platform_channel_id}`)
  await expect(page).toHaveURL(/\/channels\/telegram-fresh\/edit$/)
  await expect(page.getByText('Turn on publishing and save to finish connecting this channel.', { exact: false })).toBeVisible()
  await page.getByRole('button', { name: 'Can be a source (read)' }).click()
  await page.getByRole('button', { name: 'Can be a destination (publish)' }).click()
  await page.getByRole('button', { name: 'Save', exact: true }).click()
  await expect(page.getByLabel('Destination channel')).toHaveValue(channel.id)
  await expect(page.getByLabel('Source channel')).toHaveValue('channel-postbridge')
})

test('Telegram bot link keeps the channel when sign-in is required', async ({ page }) => {
  await mockSaasBff(page)
  await page.route('**/me', (route) => route.fulfill({ status: 401 }))
  const activationPath = '/workspaces/ws-1/migrate?channel_id=-1004256472132'
  await page.goto(activationPath)
  await expect(page).toHaveURL(/\/?\?return_to=/)
  expect(new URL(page.url()).searchParams.get('return_to')).toBe(activationPath)
})

for (const existing of [false, true]) {
  test(`managed Telegram resumes after returning to the wizard and reloading (${existing ? 'existing' : 'new'} channel)`, async ({ page }) => {
    await mockSaasBff(page)
    const workspaceId = 'ws-1'
    const endpoint = `/workspaces/${workspaceId}/external-apps/moysklad-app/telegram-bridge`
    const channelId = existing ? '-1004256472132' : '-1004256472133'
    const setup = { ticket: 'f'.repeat(64), url: 'https://t.me/postbridge_test_bot?start=test', bot: '@postbridge_test_bot' }
    let state = { state: 'idle' }
    const connections = []
    let starts = 0
    await page.addInitScript(({ workspaceId, endpoint }) => {
      sessionStorage.setItem('postbridge_workspace_entry', JSON.stringify({ workspaceId, telegramBridgePath: endpoint, token: 'managed-token' }))
      localStorage.setItem('postbridge.locale', 'en')
    }, { workspaceId, endpoint })
    await page.route(`**${endpoint}/status`, route => route.fulfill({ json: state }))
    await page.route(`**${endpoint}/start`, route => {
      starts += 1
      state = { ...setup, state: 'awaiting_bot' }
      return route.fulfill({ json: state })
    })
    await page.route(`**${endpoint}/connect`, route => {
      connections.push(route.request().postDataJSON())
      state = { state: 'connected', channel_title: 'Test destination' }
      return route.fulfill({ json: { bridge_id: 'bridge-telegram', channel_title: state.channel_title } })
    })

    await page.goto(`/workspaces/${workspaceId}/${existing ? 'channels/add' : 'migrate'}`)
    if (existing) await expect(page.getByLabel('Platform')).toHaveValue('telegram')
    await page.getByRole('button', { name: 'Get bot link', exact: true }).click()
    await expect(page.getByRole('link', { name: 'Open bot in Telegram', exact: false })).toBeVisible()
    await page.reload()
    await expect(page.getByRole('link', { name: 'Open bot in Telegram', exact: false })).toBeVisible()
    state = { ...setup, state: 'verified', channels: existing ? [{ id: channelId, title: 'Previously connected' }] : [] }
    await page.evaluate(() => window.dispatchEvent(new Event('focus')))
    await expect(page.getByText('Your Telegram account is verified.', { exact: true })).toBeVisible()
    if (existing) await page.getByLabel('Connected channel', { exact: true }).selectOption(channelId)
    else await page.getByLabel('Telegram channel', { exact: true }).fill(channelId)
    await page.reload()
    await expect(page.getByLabel('Telegram channel', { exact: true })).toHaveValue(channelId)
    await page.getByRole('region', { name: 'Connect Telegram for publishing' }).getByRole('button', { name: 'Create bridge' }).click()
    await expect(page).toHaveURL(/\/channels\?success=channel_connected$/)
    expect(starts).toBe(1)
    expect(connections).toEqual([{ ticket: setup.ticket, channel_id: channelId }])
  })
}

async function mockSaasBff(page, calls = []) {
  await page.route('**/*', async (route) => {
    const request = route.request()
    const url = new URL(request.url())
    const path = url.pathname
    const method = request.method()
    if (request.isNavigationRequest()) return route.continue()
    const json = (body, status = 200) =>
      route.fulfill({
        status,
        contentType: 'application/json',
        body: JSON.stringify(body),
      })

    if (path.startsWith('/assets/') || path === '/postbridge-mark.svg' || path.endsWith('.png') || path.endsWith('.ico')) {
      return route.continue()
    }

    if (path === '/api/news') {
      calls.push({ path, method })
      return json({ items: [], source_url: 'https://example.com/news' })
    }
    if (path === '/auth/providers') {
      calls.push({ path, method })
      return json({
        providers: [
          { id: 'yandex', label: 'Yandex', type: 'oauth', start_url: '/auth/yandex/start' },
          { id: 'email', label: 'Email', type: 'magic_code' },
          { id: 'telegram', label: 'Telegram', type: 'deep_link' },
        ],
      })
    }
    if (path === '/me') {
      calls.push({ path, method, authorization: request.headers().authorization || '' })
      return json(saasUser)
    }
    if (path === '/workspaces/ws-1/posts' && method === 'GET') {
      calls.push({ path, method })
      return json({ items: posts, total: posts.length, limit: 20, offset: 0 })
    }
    if (path === '/workspaces/ws-1/posts' && method === 'POST') {
      calls.push({ path, method, body: request.postData() || '' })
      return json(
        {
          code: 'BILLING_USAGE_X_PUBLISH_CREDITS_LIMIT',
          message: 'Monthly X publishing limit exceeded.',
          details: {
            limit: 10,
            current: 10,
            requested_delta: 1,
          },
        },
        402,
      )
    }
    if (path === '/workspaces/ws-1/channel-registry') {
      calls.push({ path, method })
      return json({
        items: [
          {
            id: 'channel-postbridge',
            platform: 'postbridge',
            title: 'Postbridge source',
            platform_channel_id: 'pb/e2e',
            can_read: true,
            can_write: true,
          },
        ],
        total: 1,
        limit: 20,
        offset: 0,
      })
    }
    if (path === '/workspaces/ws-1/media/generation-jobs') {
      calls.push({ path, method })
      return json({ items: [] })
    }
    if (path === '/workspaces/ws-1/dashboard/summary') {
      calls.push({ path, method })
      return json({
        billing: {
          plan_code: 'pro',
          ai_platform_adapt_enabled: true,
          subscription_status: 'active',
        },
        totals: {},
      })
    }
    if (path === '/workspaces/ws-1/settings') {
      calls.push({ path, method })
      return json({ image_style_prompt: '' })
    }
    if (path === '/workspaces/ws-1/core-publication-targets') {
      calls.push({ path, method })
      return json({ items: [], total: 0, limit: 20, offset: 0 })
    }
    if (path === '/workspaces/ws-1/posts/platform-previews') {
      calls.push({ path, method })
      return json({ items: [] })
    }
    if (path === '/workspaces/ws-1/agent/workspace-policy') {
      calls.push({ path, method })
      return json({
        editor_instructions: '',
        search_instructions: '',
        preferred_domains: [],
        blocked_domains: [],
        blocked_url_patterns: [],
      })
    }

    // Unspecified background API reads must not reach the running dev backend,
    // whose real 401 response would clear this test's synthetic login.
    if (['fetch', 'xhr'].includes(request.resourceType()) && (path.startsWith('/workspaces/') || path.startsWith('/api/app/'))) {
      return json({ code: 'TEST_ENDPOINT_NOT_MOCKED', message: 'No fixture for this endpoint.' }, 404)
    }

    return route.continue()
  })
}

test('general product help and content dialogue keep separate request contexts', async ({ page }, testInfo) => {
  await mockSaasBff(page)
  const requests = []
  await page.route('**/assistant/help', route => {
    const request = route.request()
    requests.push({ path: new URL(request.url()).pathname, body: request.postDataJSON() })
    return route.fulfill({ contentType: 'application/json', body: JSON.stringify({
      conversation_id: `conversation-${requests.length}`, message: 'A concise product answer.', next_action: 'no_action',
    }) })
  })
  await page.addInitScript(() => {
    localStorage.setItem('postbridge_token', 'saas-token')
    localStorage.setItem('postbridge.locale', 'en')
  })
  // The public page passes no workspace, even for an authenticated account.
  await page.goto('/home')
  await page.getByRole('button', { name: 'Open assistant', exact: true }).click()
  const widget = page.locator('.support-assistant-widget')
  await expect(widget.getByRole('button', { name: 'Content creation', exact: true })).toHaveCount(0)
  await widget.getByLabel('Question for the assistant').fill('How do channels work?')
  await widget.getByRole('button', { name: 'Ask', exact: true }).click()
  await expect(widget.getByText('A concise product answer.', { exact: true })).toBeVisible()
  expect(requests[0].path).toBe('/assistant/help')
  expect(Object.keys(requests[0].body).sort()).toEqual(['locale', 'question', 'request_key'])
  await widget.screenshot({ path: testInfo.outputPath('general-support.png') })
  await page.goto('/workspaces/ws-1/content')
  await expect(widget.getByRole('button', { name: 'Content creation', exact: true })).toHaveAttribute('aria-pressed', 'true')
  await widget.getByLabel('Question for the assistant').fill('Help plan a product video')
  await widget.getByRole('button', { name: 'Ask', exact: true }).click()
  await expect.poll(() => requests.length).toBe(2)
  expect(requests[1].path).toBe('/workspaces/ws-1/assistant/help')
  expect(requests[1].body.purpose).toBe('generation')
  expect(requests[1].body.conversation_id).toBeUndefined()
  await widget.getByRole('button', { name: 'Product help', exact: true }).click()
  await widget.getByLabel('Question for the assistant').fill('What is Postbridge?')
  await widget.getByRole('button', { name: 'Ask', exact: true }).click()
  await expect.poll(() => requests.length).toBe(3)
  expect(requests[2].path).toBe('/assistant/help')
  expect(requests[2].body.client_context).toBeUndefined()
  expect(requests[2].body.conversation_id).toBeUndefined()
})

test('video studio keeps creation simple and sends selected materials to the BFF', async ({ page }, testInfo) => {
  await mockSaasBff(page)
  const projectId = '00000000-0000-4000-8000-000000000071'
  const assetId = '00000000-0000-4000-8000-000000000072'
  let created
  let project
  let assistantContext
  await page.route('**/workspaces/ws-1/assistant/help', async (route) => {
    assistantContext = route.request().postDataJSON()
    return route.fulfill({ contentType: 'application/json', body: JSON.stringify({
      conversation_id: 'video-conversation', message: 'Your video is queued.', next_action: 'open_video',
      route: `/workspaces/ws-1/content/videos/${projectId}`,
    }) })
  })
  await page.route('**/workspaces/ws-1/videos**', async (route) => {
    const path = new URL(route.request().url()).pathname
    const reply = (body, status = 200) => route.fulfill({ status, contentType: 'application/json', body: JSON.stringify(body) })
    if (path.endsWith('/capabilities')) return reply({ enabled: true, max_upload_bytes: 67108864, max_scenes: 8 })
    if (path.endsWith('/media/upload')) return reply({ media_asset_id: assetId, url: '/sample.png', kind: 'image' }, 201)
    if (route.request().method() === 'POST' && path.endsWith('/videos')) {
      created = route.request().postDataJSON()
      const current = { id: 'revision-1', version: 1, status: 'queued', stage: 'queued', scenes: created.scenes }
      project = { id: projectId, brief: created.brief, current_version: 1, current, revisions: [current] }
      return reply(project, 201)
    }
    if (path.endsWith(`/${projectId}`)) return reply(project)
    return reply({ items: [], has_more: false })
  })
  await page.addInitScript(() => {
    window.localStorage.setItem('postbridge_token', 'saas-token')
    window.localStorage.setItem('postbridge.locale', 'en')
  })
  await page.goto('/workspaces/ws-1/content/videos')
  await page.getByRole('link', { name: 'Create video', exact: true }).click()
  await page.getByLabel('What is your video about?').fill('Show our product')
  await expect(page.getByRole('button', { name: 'Save idea', exact: true })).toBeVisible()
  await page.locator('input[type=file]').setInputFiles({ name: 'screen.png', mimeType: 'image/png', buffer: Buffer.from('test image') })
  await expect(page.getByText('screen.png', { exact: true })).toBeVisible()
  await page.getByRole('button', { name: 'Assemble video', exact: true }).click()
  await expect(page).toHaveURL(new RegExp(`/videos/${projectId}$`))
  await expect(page.getByRole('heading', { name: 'Show our product', exact: true })).toBeVisible()
  await expect(page.getByText('Waiting for assembly · Queued')).toBeVisible()
  expect(created.brief).toBe('Show our product')
  expect(created.scenes).toEqual([{ asset_id: assetId, duration_seconds: 5, caption: '' }])
  expect(created.request_key).toMatch(/^[0-9a-f-]{36}$/)
  await expect(page.locator('.video-scenes > details').first()).not.toHaveAttribute('open')
  await page.getByRole('button', { name: 'Assistant', exact: true }).click()
  await expect(page.getByText('Your video is queued.', { exact: true })).toBeVisible()
  expect(assistantContext.client_context.video_project_id).toBe(projectId)
  expect(assistantContext.page).toBe('video')
  await page.screenshot({ path: testInfo.outputPath('video-studio-desktop.png'), fullPage: true })
  await page.setViewportSize({ width: 390, height: 844 })
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true)
  await page.screenshot({ path: testInfo.outputPath('video-studio-mobile.png'), fullPage: true })
})

test('Google narration adds a language, retries without another key and preserves the original version', async ({ page }, testInfo) => {
  await mockSaasBff(page)
  const projectId = '00000000-0000-4000-8000-000000000091'
  const assetId = '00000000-0000-4000-8000-000000000092'
  let created = false
  const requests = []
  let prepared
  const russian = { id: 'ru-1', version: 1, language: 'ru', voice: 'Kore', status: 'succeeded', stage: 'ready',
    output_url: '/russian-test.mp4', usage: { tokens_charged: 11 }, scenes: [{ asset_id: assetId, duration_seconds: 3,
      caption: 'Публикуйте быстрее', narration_text: 'Попробуйте Postbridge.', speech_asset_id: assetId, speech_url: '/speech-test.wav' }] }
  const english = { ...russian, id: 'en-2', version: 2, language: 'en', output_url: '/english-test.mp4',
    scenes: [{ ...russian.scenes[0], caption: 'Publish faster', narration_text: 'Try Postbridge today.' }] }
  const project = () => ({ id: projectId, brief: 'Product demo', current_version: created ? 2 : 1,
    current: created ? english : russian, revisions: created ? [english, russian] : [russian] })
  await page.route('**/workspaces/ws-1/videos**', async (route) => {
    const path = new URL(route.request().url()).pathname
    const reply = (body, status = 200) => route.fulfill({ status, contentType: 'application/json', body: JSON.stringify(body) })
    if (path.endsWith('/capabilities')) return reply({ enabled: true, speech_enabled: true,
      speech_languages: ['ru', 'en'], speech_voices: ['Kore', 'Charon', 'Puck'], max_scenes: 8 })
    if (path.endsWith('/voice-variants')) {
      requests.push(route.request().postDataJSON()); created = true
      if (requests.length === 1) return route.abort('failed')
      return reply({ ...project(), requested_revision: english }, 201)
    }
    if (path.endsWith('/post-draft')) {
      prepared = route.request().postDataJSON()
      return reply({ project_id: projectId, version: 1, status: 'deleted' })
    }
    return reply(project())
  })
  await page.addInitScript(() => {
    window.localStorage.setItem('postbridge_token', 'saas-token')
    window.localStorage.setItem('postbridge.locale', 'en')
  })
  await page.goto(`/workspaces/ws-1/content/videos/${projectId}`)
  await page.getByRole('button', { name: 'Add language', exact: true }).click()
  await expect(page.getByRole('combobox', { name: 'Narration language', exact: true })).toHaveValue('en')
  await page.getByRole('button', { name: 'Create narrated version', exact: true }).click()
  await expect(page.getByRole('alert')).toBeVisible()
  await page.getByRole('button', { name: 'Create narrated version', exact: true }).click()
  await expect(page.getByRole('combobox', { name: 'Language and version', exact: true })).toHaveValue('2')
  expect(requests).toHaveLength(2)
  expect(requests[0]).toEqual(requests[1])
  expect(requests[0].source_version).toBe(1)
  expect(requests[0].language).toBe('en')
  await expect(page.locator('video').first()).toHaveAttribute('src', '/english-test.mp4')
  await page.getByRole('combobox', { name: 'Language and version', exact: true }).selectOption('1')
  await expect(page.locator('video').first()).toHaveAttribute('src', '/russian-test.mp4')
  await page.getByText('Scenes and settings', { exact: true }).click()
  await expect(page.getByRole('textbox', { name: 'Narration text', exact: true })).toHaveValue('Попробуйте Postbridge.')
  await page.getByRole('textbox', { name: 'Narration text', exact: true }).fill('Новая реплика.')
  await expect(page.getByRole('button', { name: 'Add language', exact: true })).toBeDisabled()
  await page.getByRole('textbox', { name: 'Narration text', exact: true }).fill('Попробуйте Postbridge.')
  // Reverting an edited transcript still requires reassembly to attach verified audio.
  await expect(page.getByRole('button', { name: 'Add language', exact: true })).toBeDisabled()
  await page.reload()
  await page.getByRole('combobox', { name: 'Language and version', exact: true }).selectOption('1')
  await page.getByRole('button', { name: 'Prepare post', exact: true }).click()
  await page.getByRole('button', { name: 'Create draft and open editor', exact: true }).click()
  await expect.poll(() => prepared).toEqual({ expected_version: 2, source_version: 1, caption: '' })
  await page.setViewportSize({ width: 390, height: 844 })
  await page.getByText('Scenes and settings', { exact: true }).click()
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true)
  await page.screenshot({ path: testInfo.outputPath('video-language-versions-mobile.png'), fullPage: true })
})

test('video autopilot accepts a task without files and exposes generated scenes for editing', async ({ page }, testInfo) => {
  await mockSaasBff(page)
  const projectId = '00000000-0000-4000-8000-000000000081'
  let created
  let assemblyObserved = false
  let edited = false
  let assistantRequest
  let manualRevision
  const scenes = [1, 2].map((number) => ({ asset_id: `00000000-0000-4000-8000-00000000008${number + 1}`,
    duration_seconds: 10, caption: `Generated scene ${number}`, kind: 'image' }))
  const firstSceneMedia = {
    asset_id: '00000000-0000-4000-8000-000000000082',
    narration_text: 'Show the product in use.',
    speech_asset_id: '00000000-0000-4000-8000-000000000084',
  }
  Object.assign(scenes[0], firstSceneMedia)
  const project = (status) => {
    const version = manualRevision ? manualRevision.expected_version + 1 : edited ? 2 : 1
    const current = { id: 'auto-revision', version, mode: edited ? 'manual' : 'autopilot', status,
      stage: status === 'running' ? 'storyboard' : 'ready', scenes: status === 'running' ? [] : scenes,
      output_url: status === 'succeeded' ? '/video-test.mp4' : null, usage: { tokens_charged: status === 'succeeded' ? 50 : 0 } }
    return { id: projectId, brief: 'Show how publishing saves time', current_version: version, current, revisions: [current] }
  }
  await page.route('**/workspaces/ws-1/assistant/help', async (route) => {
    assistantRequest = route.request().postDataJSON()
    if (assistantRequest.client_context.video_has_unsaved_changes) {
      return route.fulfill({ contentType: 'application/json', body: JSON.stringify({ conversation_id: 'video-edit',
        message: 'Save your manual edits first.', next_action: 'no_action' }) })
    }
    edited = true
    scenes[1].duration_seconds = 3
    return route.fulfill({ contentType: 'application/json', body: JSON.stringify({ conversation_id: 'video-edit',
      message: 'Scene two is now three seconds.', next_action: 'open_video',
      route: `/workspaces/ws-1/content/videos/${projectId}`,
      video_update: { project_id: projectId, version: 2, status: 'succeeded' },
    }) })
  })
  await page.route('**/workspaces/ws-1/videos**', async (route) => {
    const path = new URL(route.request().url()).pathname
    const reply = (body, status = 200) => route.fulfill({ status, contentType: 'application/json', body: JSON.stringify(body) })
    if (path.endsWith('/capabilities')) return reply({ enabled: true, autopilot_enabled: true,
      generated_media: true, max_upload_bytes: 67108864, max_scenes: 8 })
    if (route.request().method() === 'POST' && path.endsWith('/videos')) {
      created = route.request().postDataJSON()
      return reply(project('running'), 201)
    }
    if (route.request().method() === 'POST' && path.endsWith(`/${projectId}/revisions`)) {
      manualRevision = route.request().postDataJSON()
      Object.assign(scenes[0], manualRevision.scenes[0])
      return reply(project('succeeded'), 201)
    }
    if (path.endsWith(`/${projectId}`)) return reply(project(assemblyObserved ? 'succeeded' : 'running'))
    return reply({ items: [], has_more: false })
  })
  await page.addInitScript(() => {
    window.localStorage.setItem('postbridge_token', 'saas-token')
    window.localStorage.setItem('postbridge.locale', 'en')
  })
  await page.goto('/workspaces/ws-1/content/videos/new')
  await page.getByLabel('What is your video about?').fill('Show how publishing saves time')
  await expect(page.getByText('Materials are optional.', { exact: false })).toBeVisible()
  await expect(page.getByText('Video duration', { exact: true })).not.toBeVisible()
  await page.screenshot({ path: testInfo.outputPath('video-autopilot-create.png'), fullPage: true })
  await page.getByRole('button', { name: 'Create video', exact: true }).click()
  await expect(page).toHaveURL(new RegExp(`/videos/${projectId}$`))
  await expect(page.getByText('Assembling · Preparing the storyboard')).toBeVisible()
  assemblyObserved = true
  expect(created.mode).toBe('autopilot')
  expect(created.language).toBe('en')
  expect(created.scenes).toEqual([])
  await expect(page.getByRole('link', { name: 'Download', exact: true })).toBeVisible()
  await expect(page.getByText('AI units used: 50', { exact: true })).toHaveCount(0)
  await page.getByText('Scenes and settings', { exact: true }).click()
  await expect(page.getByLabel('On-screen text').first()).toHaveValue('Generated scene 1')
  await expect(page.getByLabel('On-screen text')).toHaveCount(2)
  await page.getByLabel('On-screen text').first().fill('A better opening')
  await expect(page.getByRole('button', { name: 'Assemble video', exact: true })).toBeEnabled()
  await page.getByLabel('What would you like to change?').fill('Make scene two three seconds long')
  await expect(page.getByRole('button', { name: 'Edit with the assistant', exact: true })).toBeDisabled()
  await page.getByRole('button', { name: 'Assistant', exact: true }).click()
  await expect(page.getByText('Save your manual edits first.', { exact: true })).toBeVisible()
  expect(assistantRequest.client_context.video_has_unsaved_changes).toBe(true)
  await expect(page.getByLabel('On-screen text').first()).toHaveValue('A better opening')
  await page.getByLabel('On-screen text').first().fill('Generated scene 1')
  await page.getByRole('button', { name: 'Edit with the assistant', exact: true }).click()
  await expect(page.getByText('Scene two is now three seconds.', { exact: true })).toBeVisible()
  await expect(page.getByLabel('Duration, seconds').nth(1)).toHaveValue('3')
  expect(assistantRequest.question).toBe('Make scene two three seconds long')
  expect(assistantRequest.client_context.video_project_id).toBe(projectId)
  await page.screenshot({ path: testInfo.outputPath('video-autopilot-edited.png'), fullPage: true })
  const firstScene = page.getByRole('group', { name: 'Scene 1', exact: true })
  await firstScene.getByText('Scene editing and replacement', { exact: true }).click()
  const effect = firstScene.getByRole('combobox', { name: 'Scene effect', exact: true })
  await effect.selectOption('sepia')
  await page.getByRole('button', { name: 'Assemble video', exact: true }).click()
  await expect.poll(() => manualRevision?.scenes[0].effect).toBe('sepia')
  expect(manualRevision.expected_version).toBe(2)
  expect(manualRevision.scenes[1]).not.toHaveProperty('effect')
  await expect(effect).toHaveValue('sepia')
  await effect.selectOption('none')
  await page.getByRole('button', { name: 'Assemble video', exact: true }).click()
  await expect.poll(() => manualRevision?.scenes[0].effect).toBe('none')
  expect(manualRevision.expected_version).toBe(3)
  expect(manualRevision.scenes[0]).toMatchObject(firstSceneMedia)
  await expect(effect).toHaveValue('none')
})

test('completed video prepares one editable post and recovers a lost response', async ({ page }, testInfo) => {
  await mockSaasBff(page)
  const projectId = '00000000-0000-4000-8000-000000000061'
  const postId = '00000000-0000-4000-8000-000000000062'
  const assetId = '00000000-0000-4000-8000-000000000063'
  const outputUrl = '/video-handoff.mp4'
  let receipt = null
  const preparations = []
  const postWrites = []
  const reply = (route, body) => route.fulfill({ contentType: 'application/json', body: JSON.stringify(body) })
  await page.route('**/video-handoff.mp4', (route) => route.fulfill({ contentType: 'video/mp4', body: '' }))
  await page.route(`**/workspaces/ws-1/posts/${postId}`, (route) => {
    if (route.request().method() !== 'GET') postWrites.push(route.request().postDataJSON())
    return reply(route, { id: postId, content_md: 'Try our demo', status: 'draft', media_url: outputUrl,
      created_at: '2026-10-19T00:00:00Z', updated_at: '2026-10-19T00:00:00Z',
      video_origin: { project_id: projectId, version: 1, output_asset_id: assetId, output_url: outputUrl } })
  })
  await page.route('**/workspaces/ws-1/videos**', async (route) => {
    const path = new URL(route.request().url()).pathname
    if (path.endsWith('/capabilities')) return reply(route, { enabled: true, max_scenes: 8 })
    if (path.endsWith('/post-draft')) {
      preparations.push(route.request().postDataJSON())
      receipt = { content_item_id: postId, status: 'draft' }
      if (preparations.length === 1) return route.abort('failed')
      return reply(route, { ...receipt, project_id: projectId, version: 1 })
    }
    const current = { id: 'revision', version: 1, status: 'succeeded', scenes: [
      { asset_id: assetId, duration_seconds: 5, caption: 'On-screen caption', kind: 'image' },
    ], output_url: outputUrl, usage: {}, post_draft: receipt }
    return reply(route, { id: projectId, brief: 'Private production instructions', current_version: 1, current, revisions: [current] })
  })
  await page.addInitScript(() => {
    localStorage.setItem('postbridge_token', 'saas-token')
    localStorage.setItem('postbridge.locale', 'en')
  })
  await page.goto(`/workspaces/ws-1/content/videos/${projectId}`)
  await page.getByText('Scenes and settings', { exact: true }).click()
  await page.getByLabel('On-screen text').fill('Unsaved change')
  await expect(page.getByRole('button', { name: 'Prepare post', exact: true })).toBeDisabled()
  await page.getByLabel('On-screen text').fill('On-screen caption')
  await page.getByRole('button', { name: 'Prepare post', exact: true }).click()
  await expect(page.getByLabel('Post text (optional)')).toHaveValue('')
  await page.getByLabel('Post text (optional)').fill('Try our demo')
  await page.screenshot({ path: testInfo.outputPath('video-post-draft-desktop.png'), fullPage: true })
  await page.setViewportSize({ width: 390, height: 844 })
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true)
  await page.screenshot({ path: testInfo.outputPath('video-post-draft-mobile.png'), fullPage: true })
  const prepare = page.getByRole('button', { name: 'Create draft and open editor', exact: true })
  await prepare.click()
  await expect(page.getByRole('alert')).toBeVisible()
  await prepare.click()
  await expect(page).toHaveURL(new RegExp(`/content/${postId}$`))
  await expect(page.getByRole('link', { name: 'Source video · version 1', exact: true })).toBeVisible()
  await expect(page.getByLabel('Video preview')).toBeVisible()
  await expect(page.getByLabel('Media URL', { exact: true })).toHaveCount(0)
  await expect(page.getByRole('button', { name: 'Generate', exact: true })).toHaveCount(0)
  expect(preparations).toEqual([{ expected_version: 1, caption: 'Try our demo' }, { expected_version: 1, caption: 'Try our demo' }])
  expect(postWrites).toEqual([])
  await page.getByRole('link', { name: 'Source video · version 1', exact: true }).click()
  await expect(page.getByRole('link', { name: 'Open post', exact: true })).toHaveAttribute('href', `/workspaces/ws-1/content/${postId}`)
  await expect(page.getByRole('button', { name: 'Prepare post', exact: true })).toHaveCount(0)
})

test('video delivery requires a fresh review and shows each destination result', async ({ page }, testInfo) => {
  await mockSaasBff(page)
  const postId = '00000000-0000-4000-8000-000000000051'
  const projectId = '00000000-0000-4000-8000-000000000052'
  let approved = false
  let retried = false
  let approvalBody
  let saved = 0
  const post = { id: postId, content_md: 'Exact caption', title: 'A video', status: 'draft', media_url: '/approval-video.mp4',
    video_origin: { project_id: projectId, version: 1, output_asset_id: 'asset', output_url: '/approval-video.mp4' },
    created_at: '2026-10-19T00:00:00Z', updated_at: '2026-10-19T00:00:00Z' }
  const view = () => ({ enabled: true, snapshot_hash: 'a'.repeat(64), approval_id: approved ? 'approval' : null,
    snapshot: { text: `${post.title}\n\n${post.content_md}`, version: 1, output_url: post.media_url },
    destinations: [{ id: 'first', title: 'First channel' }, { id: 'second', title: 'Second channel' }],
    targets: approved ? [{ id: 'target-first', title: 'First channel', status: 'published', external_url: 'https://t.me/demo/7' },
      { id: 'target-second', title: 'Second channel', status: retried ? 'unknown' : 'failed', error_code: 'EXTERNAL_API_TELEGRAM_PUBLISH_ERROR' }] : [] })
  const reply = (route, body) => route.fulfill({ contentType: 'application/json', body: JSON.stringify(body) })
  await page.route('**/approval-video.mp4', (route) => route.fulfill({ contentType: 'video/mp4', body: '' }))
  await page.route(`**/workspaces/ws-1/posts/${postId}`, (route) => {
    if (route.request().method() === 'PATCH') { saved++; Object.assign(post, route.request().postDataJSON()) }
    return reply(route, post)
  })
  await page.route('**/workspaces/ws-1/videos/posts/**', (route) => {
    const path = new URL(route.request().url()).pathname
    if (path.endsWith('/approve')) { approved = true; approvalBody = route.request().postDataJSON() }
    if (path.endsWith('/retry')) { expect(path).toContain('/target-second/retry'); retried = true }
    return reply(route, view())
  })
  await page.addInitScript(() => {
    localStorage.setItem('postbridge_token', 'saas-token')
    localStorage.setItem('postbridge.locale', 'en')
  })
  await page.goto(`/workspaces/ws-1/content/${postId}`)
  const card = page.getByRole('region', { name: 'Video delivery', exact: true })
  await expect(page.locator('.support-assistant-widget')).toHaveClass(/is-collapsed/)
  await expect(page.getByRole('button', { name: 'Publish', exact: true })).toHaveCount(0)
  await expect(page.getByLabel('Schedule publication')).toHaveCount(0)
  await card.getByRole('button', { name: 'Save and review delivery', exact: true }).click()
  await expect(card.locator('pre')).toHaveText('A video\n\nExact caption')
  await card.getByLabel('First channel · Telegram').check()
  await card.getByLabel('Second channel · Telegram').check()
  await page.locator('#title').fill('A revised title')
  await expect(card.getByRole('button', { name: 'Confirm and send', exact: true })).toBeDisabled()
  await card.getByRole('button', { name: 'Save and review delivery', exact: true }).click()
  await expect(card.locator('pre')).toHaveText('A revised title\n\nExact caption')
  await card.screenshot({ path: testInfo.outputPath('video-publication-desktop.png') })
  await page.setViewportSize({ width: 390, height: 844 })
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true)
  await card.screenshot({ path: testInfo.outputPath('video-publication-mobile.png') })
  await card.getByRole('button', { name: 'Confirm and send', exact: true }).click()
  expect(approvalBody).toEqual({ expected_snapshot: 'a'.repeat(64), channel_ids: ['first', 'second'], options: { first: { format: 'video' }, second: { format: 'video' } } })
  expect(saved).toBe(2)
  await expect(page.locator('#title')).toBeDisabled()
  await expect(card.getByRole('link', { name: 'Open publication', exact: true })).toHaveAttribute('href', 'https://t.me/demo/7')
  await card.getByRole('button', { name: 'Retry rejected delivery', exact: true }).click()
  await expect(card.getByText('Check delivery result', { exact: false })).toBeVisible()
  await expect(card.getByRole('button', { name: 'Retry rejected delivery', exact: true })).toHaveCount(0)
})

test('approved video supports local delivery time and an idempotent reschedule', async ({ page }, testInfo) => {
  await mockSaasBff(page)
  const postId = '00000000-0000-4000-8000-000000000041'
  const projectId = '00000000-0000-4000-8000-000000000042'
  const day = new Date(Date.now() + 3 * 86400000).toISOString().slice(0, 10)
  let approved = false
  let missed = false
  let cancelled = false
  let approvalBody
  let delivery
  const moves = []
  const post = { id: postId, content_md: 'A scheduled video', status: 'draft', media_url: '/scheduled-video.mp4',
    video_origin: { project_id: projectId, version: 1, output_asset_id: 'asset', output_url: '/scheduled-video.mp4' },
    created_at: '2026-10-19T00:00:00Z', updated_at: '2026-10-19T00:00:00Z' }
  const view = () => ({ enabled: true, snapshot_hash: 'a'.repeat(64), approval_id: approved ? 'approval' : null,
    snapshot: { text: post.content_md, version: 1, output_url: post.media_url }, delivery,
    destinations: [{ id: 'target-channel', title: 'Video channel' }],
    targets: approved ? [{ id: 'target', title: 'Video channel', status: cancelled ? 'cancelled' : missed ? 'expired' : 'pending', error_code: missed ? 'VIDEO_DELIVERY_MISSED' : null }] : [] })
  const reply = (route, body) => route.fulfill({ contentType: 'application/json', body: JSON.stringify(body) })
  await page.route('**/scheduled-video.mp4', (route) => route.fulfill({ contentType: 'video/mp4', body: '' }))
  await page.route(`**/workspaces/ws-1/posts/${postId}`, (route) => reply(route, post))
  await page.route('**/workspaces/ws-1/videos/posts/**', (route) => {
    const path = new URL(route.request().url()).pathname
    if (path.endsWith('/approve')) {
      approvalBody = route.request().postDataJSON(); approved = true
      delivery = { version: 1, publish_at: approvalBody.publish_at, timezone: approvalBody.timezone,
        deadline_at: new Date(new Date(approvalBody.publish_at).getTime() + 900000).toISOString(),
        history: [{ version: 1, publish_at: approvalBody.publish_at, timezone: approvalBody.timezone }] }
    }
    if (path.endsWith('/reschedule')) {
      const body = route.request().postDataJSON(); moves.push(body)
      if (moves.length === 1) {
        delivery = { ...delivery, version: 2, publish_at: body.publish_at,
          deadline_at: new Date(new Date(body.publish_at).getTime() + 900000).toISOString(),
          history: [...delivery.history, { version: 2, publish_at: body.publish_at, timezone: body.timezone }] }
        missed = false
        return route.abort('failed')
      }
    }
    if (path.endsWith('/cancel')) cancelled = true
    return reply(route, view())
  })
  await page.addInitScript(() => {
    localStorage.setItem('postbridge_token', 'saas-token')
    localStorage.setItem('postbridge.locale', 'en')
  })
  await page.goto(`/workspaces/ws-1/content/${postId}`)
  const card = page.getByRole('region', { name: 'Video delivery', exact: true })
  await card.getByRole('button', { name: 'Save and review delivery', exact: true }).click()
  await expect(card.getByLabel('Delivery date and time')).toHaveCount(0)
  await card.getByLabel('Video channel · Telegram').check()
  await card.getByLabel('Send later', { exact: true }).check()
  await expect(card.getByRole('button', { name: 'Confirm and schedule', exact: true })).toBeDisabled()
  await card.getByLabel('Delivery timezone').selectOption('Asia/Novosibirsk')
  await card.getByLabel('Delivery date and time').fill(`${day}T09:15`)
  await card.screenshot({ path: testInfo.outputPath('video-delivery-time-desktop.png') })
  await page.setViewportSize({ width: 390, height: 844 })
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true)
  await card.screenshot({ path: testInfo.outputPath('video-delivery-time-mobile.png') })
  await card.getByRole('button', { name: 'Confirm and schedule', exact: true }).click()
  expect(approvalBody).toEqual({ expected_snapshot: 'a'.repeat(64), channel_ids: ['target-channel'], options: { 'target-channel': { format: 'video' } },
    publish_at: new Date(`${day}T09:15:00+07:00`).toISOString(), timezone: 'Asia/Novosibirsk' })
  missed = true
  await page.reload()
  await expect(card.getByText('Delivery window missed', { exact: false })).toBeVisible()
  await card.getByRole('button', { name: 'Change delivery time', exact: true }).click()
  await card.getByLabel('Delivery date and time').fill(`${day}T10:15`)
  const confirm = card.getByRole('button', { name: 'Confirm new time', exact: true })
  await confirm.click()
  await expect(card.getByRole('alert')).toBeVisible()
  await confirm.click()
  await expect(confirm).toHaveCount(0)
  expect(moves).toEqual([{ expected_schedule_version: 1, publish_at: new Date(`${day}T10:15:00+07:00`).toISOString(), timezone: 'Asia/Novosibirsk' },
    { expected_schedule_version: 1, publish_at: new Date(`${day}T10:15:00+07:00`).toISOString(), timezone: 'Asia/Novosibirsk' }])
  await card.getByRole('button', { name: 'Cancel deliveries still queued', exact: true }).click()
  await expect(card.getByText('Cancelled', { exact: false })).toBeVisible()
})

test('video schedules use assistant review cards and retain pause and draft history', async ({ page }, testInfo) => {
  await mockSaasBff(page)
  const taskId = '00000000-0000-4000-8000-000000000091'
  const projectId = '00000000-0000-4000-8000-000000000092'
  const runId = '00000000-0000-4000-8000-000000000093'
  let task
  let question
  let applied = 0
  let directCreates = 0
  const reply = (route, body) => route.fulfill({ contentType: 'application/json', body: JSON.stringify(body) })
  await page.route('**/workspaces/ws-1/videos**', (route) => {
    const path = new URL(route.request().url()).pathname
    if (path.endsWith('/schedules')) return reply(route, { items: task ? [task] : [] })
    if (path.endsWith('/capabilities')) return reply(route, { enabled: true, autopilot_enabled: true,
      supports_schedules: true, max_upload_bytes: 67108864, max_scenes: 8 })
    const current = { id: 'revision', version: 1, status: 'succeeded', scenes: [], usage: {} }
    return reply(route, { id: projectId, brief: 'A weekly product video', current_version: 1, current,
      revisions: [current], origin: { agent_task_id: taskId, agent_run_id: runId } })
  })
  await page.route('**/workspaces/ws-1/agent/**', (route) => {
    const request = route.request()
    const path = new URL(request.url()).pathname
    if (path.endsWith('/tasks') && request.method() === 'POST') directCreates += 1
    if (path.endsWith('/runs')) return reply(route, { items: task ? [{ id: runId, agent_task_id: taskId,
      graph_name: 'video_autopilot', status: 'awaiting_review', created_at: '2026-10-19T02:30:00Z',
      video_execution: { project_id: projectId } }] : [] })
    if (path.endsWith('/pause')) { task.status = 'paused'; return reply(route, task) }
    return reply(route, { items: [] })
  })
  await page.route('**/workspaces/ws-1/assistant/help', (route) => {
    question = route.request().postDataJSON()
    return reply(route, { conversation_id: 'schedule-review', message: 'Review this schedule.', video_action: {
      id: '42', kind: 'schedule', status: 'proposed', summary: { brief: 'A weekly product video', frequency: 'daily',
        time: '09:30', timezone: 'Asia/Novosibirsk', max_units_per_month: 1000, language: 'en', count: 1,
        material_folder: 'Product', material_limit: 3, variants: [{ language: 'ru', voice: 'Kore', voice_style: 'warm' }] } } })
  })
  await page.route('**/workspaces/ws-1/assistant/actions/42/apply', (route) => {
    applied += 1
    task = { id: taskId, goal_text: 'A weekly product video', status: 'active', timezone: 'Asia/Novosibirsk',
      next_run_at: '2026-10-20T02:30:00Z' }
    return reply(route, { route: `/workspaces/ws-1/agents/videos?task=${taskId}` })
  })
  await page.addInitScript(() => {
    window.localStorage.setItem('postbridge_token', 'saas-token')
    window.localStorage.setItem('postbridge.locale', 'en')
  })
  await page.goto('/workspaces/ws-1/agents/videos')
  await expect(page.getByRole('heading', { name: 'Ask the assistant to create videos' })).toBeVisible()
  await expect(page.locator('.video-studio select, .video-studio input[type=number]')).toHaveCount(0)
  await page.getByLabel('What should the assistant do?').fill('Create from the Product folder daily at 09:30 Novosibirsk in English and Russian; up to 1000 units a month.')
  await page.locator('.video-studio form').getByRole('button', { name: 'Assistant', exact: true }).click()
  await expect(page.getByText('Proposed schedule', { exact: true })).toBeVisible()
  expect(question.page).toBe('video')
  expect(question.question).toContain('Product folder')
  expect(applied).toBe(0)
  expect(directCreates).toBe(0)
  await expect(page.getByText('Folder: Product · Up to 3 materials per run', { exact: true })).toBeVisible()
  await page.screenshot({ path: testInfo.outputPath('video-schedule-review.png'), fullPage: true })
  await page.setViewportSize({ width: 390, height: 844 })
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true)
  await page.screenshot({ path: testInfo.outputPath('video-schedule-mobile.png'), fullPage: true })
  await page.getByRole('button', { name: 'Enable schedule', exact: true }).click()
  await expect(page.getByRole('heading', { name: 'A weekly product video', exact: true })).toBeVisible()
  expect(applied).toBe(1)
  await page.getByRole('button', { name: 'Pause', exact: true }).click()
  await expect(page.getByRole('button', { name: 'Pause', exact: true })).toHaveCount(0)
  await page.getByRole('button', { name: 'Edit with assistant', exact: true }).click()
  await page.getByLabel('What should the assistant do?').fill('Resume this schedule')
  await page.locator('.video-studio form').getByRole('button', { name: 'Assistant', exact: true }).click()
  await expect.poll(() => question.question).toContain('A weekly product video')
  await expect.poll(() => question.question).toContain('Resume this schedule')
  await page.getByRole('button', { name: 'Collapse', exact: true }).click()
  await expect(page.getByText('Ready to review', { exact: false })).toBeVisible()
  await page.getByRole('link', { name: 'Open project', exact: true }).click()
  await expect(page).toHaveURL(new RegExp(`/content/videos/${projectId}$`))
  await expect(page.getByRole('link', { name: 'Open schedule', exact: true })).toHaveAttribute('href', `/workspaces/ws-1/agents/videos?task=${taskId}`)
})

async function mockAdapterContractApi(page, calls = []) {
  await page.route('**/*', async (route) => {
    const request = route.request()
    const url = new URL(request.url())
    const pathWithSearch = `${url.pathname}${url.search}`
    const path = url.pathname
    const method = request.method()

    if (
      path.startsWith('/src/') ||
      path.startsWith('/node_modules/') ||
      path.startsWith('/@') ||
      path.startsWith('/assets/') ||
      path.endsWith('.svg') ||
      path.endsWith('.png') ||
      path.endsWith('.ico')
    ) {
      return route.continue()
    }

    calls.push({
      path: pathWithSearch,
      method,
      authorization: request.headers().authorization || '',
      body: request.postData() || '',
    })

    return route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify({
        id: 'ok',
        items: [],
        providers: [],
        token: 'token',
        deep_link: 'https://t.me/postbridge_bot?start=web_test',
        session_token: 'tg-session',
        url: 'https://example.test/auth',
        status: 'pending',
      }),
    })
  })
}

test('returns an OAuth provider login to the server-side consent endpoint', async ({ page }) => {
  const returnTo = '/oauth/authorize?response_type=code&client_id=mcp-test&state=state-1'
  await page.route(`**${returnTo}`, async (route) => {
    await route.fulfill({
      status: 200,
      contentType: 'text/html',
      body: '<h1>OAuth consent reached</h1>',
    })
  })
  await page.addInitScript((value) => {
    window.sessionStorage.setItem('postbridge.auth_return_to', value)
    window.sessionStorage.setItem('postbridge.oauth_callback_expected', String(Date.now()))
  }, returnTo)

  await page.goto('/#token=oauth-session-token')

  await expect(page).toHaveURL(new RegExp(`${returnTo.replace(/[?]/g, '\\?')}$`))
  await expect(page.getByRole('heading', { name: 'OAuth consent reached' })).toBeVisible()
})

test('clears stale MCP return_to when opening login without return_to query', async ({ page }) => {
  const staleReturnTo = '/oauth/authorize?response_type=code&client_id=mcp-test&state=old'
  await mockSaasBff(page)
  await page.addInitScript((value) => {
    window.sessionStorage.setItem('postbridge.auth_return_to', value)
  }, staleReturnTo)

  await page.goto('/login')

  await expect
    .poll(() => page.evaluate(() => window.sessionStorage.getItem('postbridge.auth_return_to')))
    .toBeNull()
})

test('does not redirect OAuth hash logins to a stale MCP return_to', async ({ page }) => {
  const staleReturnTo = '/oauth/authorize?response_type=code&client_id=mcp-test&state=old'
  const calls = []
  await mockSaasBff(page, calls)

  await page.goto('/login')
  await page.evaluate((value) => {
    window.sessionStorage.setItem('postbridge.auth_return_to', value)
  }, staleReturnTo)
  await page.reload()
  await expect
    .poll(() => page.evaluate(() => window.sessionStorage.getItem('postbridge.auth_return_to')))
    .toBeNull()
  await page.evaluate(() => {
    window.sessionStorage.setItem('postbridge.oauth_callback_expected', String(Date.now()))
  })
  await page.goto('/dashboard#token=oauth-session-token')

  await expect(page).toHaveURL(/\/workspaces\/ws-1\/content$/)
  await expect(page.getByRole('heading', { name: 'Content' })).toBeVisible()
})

test('renders the configured Yandex login provider', async ({ page }) => {
  await mockSaasBff(page)

  await page.goto('/login')

  const yandexLogin = page.locator('a[href="/auth/yandex/start"]')
  await expect(yandexLogin).toBeVisible()
  await expect(yandexLogin).toContainText('Yandex')
})

test('mobile public navigation stays compact and opens only on demand', async ({ page }, testInfo) => {
  await mockSaasBff(page)
  await page.setViewportSize({ width: 390, height: 844 })
  await page.goto('/login')
  const header = page.locator('.public-header')
  const nav = header.getByRole('navigation')
  const email = page.locator('main input[type="email"]')
  await expect(email).toBeVisible()
  for (const width of [320, 390, 768, 960]) {
    await page.setViewportSize({ width, height: 844 })
    await expect(nav).toBeHidden()
    expect((await header.boundingBox()).height).toBeLessThanOrEqual(65)
    expect((await email.boundingBox()).y).toBeLessThan(400)
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true)
  }
  await page.setViewportSize({ width: 390, height: 844 })
  await page.screenshot({ path: testInfo.outputPath('mobile-login-closed.png') })
  await header.getByRole('button', { name: 'Open menu' }).click()
  await expect(nav).toBeVisible()
  expect((await header.boundingBox()).height).toBeLessThanOrEqual(65)
  await nav.locator('summary').click()
  await expect(nav.locator('.public-nav-menu-list')).toBeVisible()
  const menu = await nav.boundingBox()
  expect(menu.x).toBeGreaterThanOrEqual(0)
  expect(menu.x + menu.width).toBeLessThanOrEqual(390)
  expect(menu.y + menu.height).toBeLessThanOrEqual(844)
  await page.screenshot({ path: testInfo.outputPath('mobile-login-menu.png') })
  await page.setViewportSize({ width: 844, height: 390 })
  const landscapeMenu = await nav.boundingBox()
  expect(landscapeMenu.y + landscapeMenu.height).toBeLessThanOrEqual(390)
  await page.setViewportSize({ width: 390, height: 844 })
  await page.keyboard.press('Escape')
  await expect(nav).toBeHidden()
  await expect(header.getByRole('button', { name: 'Open menu' })).toBeFocused()
  await header.getByRole('button', { name: 'Open menu' }).click()
  await page.mouse.click(4, 100)
  await expect(nav).toBeHidden()
  await header.getByRole('button', { name: 'Open menu' }).click()
  await nav.getByRole('link', { name: 'News', exact: true }).click()
  await expect(page).toHaveURL('/news')
  await expect(header.getByRole('navigation')).toBeHidden()
  await page.setViewportSize({ width: 1280, height: 900 })
  await expect(header.getByRole('navigation')).toBeVisible()
  await expect(header.getByRole('button', { name: 'Open menu' })).toBeHidden()
})

test('accepts a legacy OAuth callback token on the dashboard route', async ({ page }) => {
  const calls = []
  await mockSaasBff(page, calls)
  await page.addInitScript(() => {
    window.sessionStorage.setItem('postbridge.oauth_callback_expected', String(Date.now()))
  })

  await page.goto('/dashboard#token=oauth-session-token')

  await expect(page).toHaveURL(/\/workspaces\/ws-1\/content$/)
  await expect(page.getByRole('heading', { name: 'Content' })).toBeVisible()
  await expect
    .poll(() => page.evaluate(() => window.localStorage.getItem('postbridge_token')))
    .toBe('oauth-session-token')
  expect(calls).toEqual(
    expect.arrayContaining([
      expect.objectContaining({ path: '/me', method: 'GET', authorization: 'Bearer oauth-session-token' }),
    ]),
  )
})

test('ignores crafted OAuth callback tokens without a pending provider login', async ({ page }) => {
  await mockSaasBff(page)

  await page.goto('/dashboard#token=oauth-session-token')

  await expect(page).toHaveURL('/dashboard')
  await expect
    .poll(() => page.evaluate(() => window.localStorage.getItem('postbridge_token')))
    .toBeNull()
})

test('keeps SaaS public marketing surfaces at root', async ({ page }) => {
  const calls = []
  await mockSaasBff(page, calls)

  await page.goto('/')
  await expect(page).toHaveURL('/')
  await expect(page.getByLabel('Main navigation').getByRole('link', { name: 'Pricing' })).toBeVisible()
  await expect(page.getByLabel('Main navigation').getByRole('link', { name: 'News' })).toBeVisible()

  await page.goto('/pricing')
  await expect(page).toHaveURL('/pricing')
  await expect(page.getByRole('heading', { name: 'Plans for AI and publication sync' })).toBeVisible()
})

for (const locale of ['ru', 'en']) {
  const ru = locale === 'ru'

  test(`publishing terminology ${locale} prices and counts active sync bridges`, async ({ page }) => {
    await mockSaasBff(page)
    await page.addInitScript(locale => {
      localStorage.setItem('postbridge_token', 'saas-token')
      localStorage.setItem('postbridge.locale', locale)
    }, locale)
    const plans = [
      { code: 'free', display_name: 'Free', max_channels: 1, price_usd_minor: 0 },
      { code: 'pro', display_name: 'Pro', max_channels: 3, price_usd_minor: 1900, price_rub: 1990 },
      { code: 'agency', display_name: 'Agency', max_channels: 10, price_usd_minor: 5900, price_rub: 5990 },
    ]
    let activeBridges = 2
    await page.route('**/billing/catalog', route => route.fulfill({ json: { market: ru ? 'ru' : 'io', items: plans } }))
    await page.route('**/workspaces/ws-1/billing/plans', route => route.fulfill({ json: { items: plans } }))
    await page.route('**/workspaces/ws-1/dashboard/summary', route => route.fulfill({ json: {
      channels_count: activeBridges, billing: { plan_code: 'pro', status: 'active' },
    } }))
    await page.goto('/pricing')
    const unit = ru ? 'Активные мосты синхронизации' : 'Active sync bridges'
    const limitText = limit => ru ? `Активных мостов синхронизации — до ${limit}` : `Active sync bridges — up to ${limit}`
    for (const [plan, limit] of [['Free', 1], ['Pro', 3], ['Agency', 10]]) {
      const card = page.locator('.pricing-card').filter({ has: page.getByRole('heading', { name: plan, exact: true }) })
      await expect(card.getByText(limitText(limit), { exact: true })).toBeVisible()
      if (plan === 'Pro') await expect(card.locator('.pricing-price-line')).toHaveText(ru ? '1 990 ₽' : '$19')
    }
    await expect(page.getByRole('row').filter({ has: page.getByRole('cell', { name: unit, exact: true }) })
      .getByRole('cell')).toHaveText([unit, '1', '3', '10'])

    await page.goto('/workspaces/ws-1/settings')
    const countLabel = ru ? 'Ваши активные мосты синхронизации' : 'Your active sync bridges'
    const counter = page.locator('.status-row').filter({ hasText: countLabel }).locator('strong')
    await expect(counter).toHaveText('2')
    await page.getByRole('button', { name: ru ? 'Сменить тариф' : 'Change plan', exact: true }).click()
    await expect(page.locator('.plan-item .muted').filter({ hasText: /синхронизации|sync bridges/ }))
      .toHaveText([limitText(1), limitText(3), limitText(10)])
    activeBridges = 0
    await page.reload()
    await expect(counter).toHaveText('0')
  })

  test(`publishing terminology ${locale} separates platforms from named channels and retains manual review`, async ({ page }) => {
    await mockSaasBff(page)
    await page.addInitScript(locale => {
      localStorage.setItem('postbridge_token', 'saas-token')
      localStorage.setItem('postbridge.locale', locale)
    }, locale)
    const publications = []
    await page.route('**/workspaces/ws-1/posts/platform-previews', route => {
      const body = route.request().postDataJSON()
      return route.fulfill({ json: { items: [{
        platform: 'telegram', text: body.content_md, limit: 4096,
        original_length: body.content_md.length, adapted_length: body.content_md.length, truncated: false,
        adaptation_mode: 'ai_review', adaptation_status: body.include_ai_adaptation ? 'needs_review' : 'manual_preview_required',
        targets: [
          { title: 'Editorial', platform_channel_id: '-100111' },
          { title: 'Updates', platform_channel_id: '-100222' },
        ],
      }] } })
    })
    await page.route('**/workspaces/ws-1/posts', route => {
      if (route.request().method() !== 'POST') return route.fallback()
      const body = route.request().postDataJSON()
      publications.push(body)
      return route.fulfill({ json: { id: 'checked-draft', ...body }, status: 201 })
    })
    await page.goto('/workspaces/ws-1/content/new')
    await page.getByRole('button', { name: ru ? 'Скрыть помощника' : 'Hide assistant', exact: true }).click()
    await page.locator('.w-md-editor textarea').first().fill('Studio update')
    await expect(page.getByText(ru ? 'Платформы для ИИ-предпросмотра — TELEGRAM' : 'Platforms for AI preview — TELEGRAM', { exact: true })).toBeVisible()
    await expect(page.getByText(ru ? 'Каналы публикации — Editorial, Updates' : 'Publishing channels — Editorial, Updates', { exact: true })).toBeVisible()
    const publish = page.getByRole('button', { name: ru ? 'Опубликовать' : 'Publish', exact: true })
    await publish.click()
    await expect(page.getByText(ru ? 'Сначала сгенерируйте ИИ-предпросмотр для режима ручной проверки.' : 'Generate the AI preview first for manual review mode.')).toBeVisible()
    expect(publications).toHaveLength(0)
    await page.getByRole('button', { name: ru ? 'Сгенерировать ИИ-предпросмотр' : 'Generate AI preview', exact: true }).click()
    await expect(page.locator('.post-editor-platform-preview-status'))
      .toHaveText(ru ? 'Проверьте текст перед отправкой.' : 'Review the text before sending.')
    await publish.click()
    await expect(page.locator('.post-editor-review-gate').filter({ hasText: /TELEGRAM/ }))
      .toContainText(ru ? 'Проверьте текст для платформ TELEGRAM' : 'for these platforms in “Bridge preview” — TELEGRAM')
    expect(publications).toHaveLength(0)
    await page.getByRole('button', { name: ru ? 'Проверил, опубликовать' : 'Checked, publish', exact: true }).click()
    await expect(page).toHaveURL('/workspaces/ws-1/content')
    expect(publications).toMatchObject([{ content_md: 'Studio update', status: 'published', bridge_review_approved: true }])
  })
}

test('uses SaaS BFF contracts for an authenticated workspace', async ({ page }) => {
  const calls = []
  await mockSaasBff(page, calls)
  await page.addInitScript(() => {
    window.localStorage.setItem('postbridge_token', 'saas-token')
  })

  await page.goto('/')

  await expect(page).toHaveURL(/\/workspaces\/ws-1\/content$/)
  await expect(page.getByRole('heading', { name: 'Content' })).toBeVisible()
  await expect(page.getByText('Hosted smoke draft')).toBeVisible()

  expect(calls).toEqual(
    expect.arrayContaining([
      expect.objectContaining({ path: '/me', method: 'GET', authorization: 'Bearer saas-token' }),
      expect.objectContaining({ path: '/workspaces/ws-1/posts', method: 'GET' }),
      expect.objectContaining({ path: '/workspaces/ws-1/media/generation-jobs', method: 'GET' }),
    ]),
  )
  expect(calls.some((call) => call.path.startsWith('/api/app/'))).toBe(false)
})

test('shows the worldwide IANA timezone catalog for the IO market', async ({ page }) => {
  const calls = []
  await mockSaasBff(page, calls)
  await page.addInitScript(() => {
    window.localStorage.setItem('postbridge_token', 'saas-token')
    window.localStorage.setItem('postbridge.locale', 'en')
  })

  await page.goto('/')
  await expect(page).toHaveURL(/\/workspaces\/ws-1\/content$/)
  await page.getByRole('link', { name: 'Settings', exact: true }).click()
  await expect(page).toHaveURL(/\/workspaces\/ws-1\/settings$/)

  const timezoneSelect = page.getByLabel('Time zone')
  await expect(timezoneSelect).toBeVisible()
  const options = timezoneSelect.locator('option')
  await expect(options).toHaveCount(40)
  await expect(timezoneSelect.locator('option[value="UTC"]')).toHaveText(
    '(UTC+00:00) Coordinated Universal Time',
  )
  await expect(timezoneSelect.locator('option[value="Europe/London"]')).toContainText(
    'United Kingdom & Ireland Time',
  )
  await expect(timezoneSelect.locator('option[value="America/New_York"]')).toContainText(
    'Eastern Time — US & Canada',
  )
  await expect(timezoneSelect.locator('option[value="Asia/Tokyo"]')).toContainText(
    'Japan Standard Time',
  )
  expect((await options.allTextContents()).every((label) => !label.includes('/'))).toBe(true)
  await expect(options.filter({ hasText: /MSK[+−]/ })).toHaveCount(0)

  const russianCatalog = await page.evaluate(async () => {
    const { getTimezoneSelectOptions } = await import('/src/timezoneOptions.js')
    return getTimezoneSelectOptions((key) => (key === 'timezone.msk' ? 'MSK' : key), 'ru')
  })
  expect(russianCatalog).toHaveLength(11)
  expect(russianCatalog.every(({ label }) => label.includes('MSK'))).toBe(true)
})

test('shows an upgrade paywall when X publishing credits are exhausted', async ({ page }) => {
  const calls = []
  await mockSaasBff(page, calls)
  await page.addInitScript(() => {
    window.localStorage.setItem('postbridge_token', 'saas-token')
    window.localStorage.setItem('postbridge.locale', 'en')
  })

  await page.goto('/workspaces/ws-1/content/new')

  await expect(page.getByRole('heading', { name: 'New post' })).toBeVisible()
  await page.getByRole('textbox', { name: 'Title' }).fill('X paywall smoke')
  const editor = page.locator('.w-md-editor textarea').first()
  await expect(editor).toBeVisible()
  await editor.fill('A short X post that should hit the monthly credit paywall.')

  await page.getByRole('button', { name: 'Publish' }).click()

  await expect(page.getByRole('heading', { name: 'X publishing limit reached' })).toBeVisible()
  await expect(page.getByText('Your plan includes 10 X credits per month.')).toBeVisible()
  const metrics = page.locator('.post-editor-x-paywall-metrics')
  await expect(metrics.getByText('0')).toBeVisible()
  await expect(metrics.getByText('remaining')).toBeVisible()
  await expect(metrics.getByText('1')).toBeVisible()
  await expect(metrics.getByText('needed now')).toBeVisible()
  await expect(page.getByRole('button', { name: 'Upgrade plan' })).toBeVisible()
  await expect(page.getByText('Monthly X publishing limit exceeded.')).toHaveCount(0)
  await expect(page).toHaveURL(/\/workspaces\/ws-1\/content\/new$/)

  expect(calls).toEqual(
    expect.arrayContaining([
      expect.objectContaining({ path: '/workspaces/ws-1/posts', method: 'POST' }),
    ]),
  )
})

test('keeps SaaS adapter contracts on BFF paths', async ({ page }) => {
  const calls = []
  await mockAdapterContractApi(page, calls)
  await page.goto('/')
  await page.evaluate(async () => {
    window.localStorage.setItem('postbridge_token', 'saas-token')
    const [
      account,
      agent,
      auth,
      authFlows,
      billing,
      bridges,
      channels,
      content,
      dashboard,
      jobs,
      media,
      news,
      publicationTargets,
      workspaceSettings,
    ] = await Promise.all([
      import('/src/adapters/account.js'),
      import('/src/adapters/agent.js'),
      import('/src/adapters/auth.js'),
      import('/src/adapters/authFlows.js'),
      import('/src/adapters/billing.js'),
      import('/src/adapters/bridges.js'),
      import('/src/adapters/channels.js'),
      import('/src/adapters/content.js'),
      import('/src/adapters/dashboard.js'),
      import('/src/adapters/jobs.js'),
      import('/src/adapters/media.js'),
      import('/src/adapters/news.js'),
      import('/src/adapters/publicationTargets.js'),
      import('/src/adapters/workspaceSettings.js'),
    ])

    const ws = 'ws-1'
    await auth.loadCurrentUser()
    await authFlows.listAuthProviders()
    await authFlows.requestMagicLink({ email: 'user@example.test' })
    await authFlows.verifyMagicLink({ code: 'ABC123' })
    await authFlows.startTelegramWebLinkSession()
    await authFlows.fetchTelegramWebLinkStatus('tg-session')
    await account.updateCurrentUser({ timezone: 'Europe/Moscow' })

    await content.listContentItems(ws, { status: 'draft', limit: 10, offset: 5 })
    await content.getContentItem(ws, 'post-1')
    await content.createContentItem(ws, { title: 'Draft' })
    await content.updateContentItem(ws, 'post-1', { title: 'Updated' })
    await content.deleteContentItem(ws, 'post-1')

    await channels.listChannelRegistry(ws)
    await channels.getChannelRegistryItem(ws, 'channel-1')
    await channels.createChannelRegistryItem(ws, { platform: 'telegram', title: 'TG' })
    await channels.updateChannelRegistryItem(ws, 'channel-1', { title: 'TG updated' })
    await channels.deleteChannelRegistryItem(ws, 'channel-1')
    await channels.validateChannelRegistryItem(ws, { platform: 'telegram', platform_channel_id: '@postbridge' })
    await channels.requestMaxChannelVerification(ws, '-123')
    await channels.verifyMaxChannel(ws, { platform_channel_id: '-123', code: '1234' })
    await channels.createVkCommunityCredential(ws, { code: 'vk-code' })
    await channels.getLinkedinAuthorizeUrl(ws)
    await channels.listLinkedinOrganizations(ws, { code: 'li-code' })
    await channels.createLinkedinAccessTokenCredential(ws, { code: 'li-code' })
    await channels.createConnection(ws, { source_channel_id: 'src', target_channel_id: 'dst' })

    await bridges.listBridges(ws)
    await bridges.updateBridge(ws, 'bridge-1', { adaptation_mode: 'rule_only' })
    await bridges.deleteBridge(ws, 'bridge-1')

    await dashboard.getDashboardSummary(ws)
    await dashboard.listDashboardJobs(ws)
    await jobs.startHistoricalImportJob(ws, { bridge_id: 'bridge-1' })
    await jobs.getJob(ws, 'job-1')
    await jobs.runJobAction(ws, 'job-1', 'pause')
    await jobs.deleteJob(ws, 'job-1')

    await billing.listBillingPlans(ws)
    await billing.requestBillingEmail({ email: 'billing@example.test' })
    await billing.verifyBillingEmail({ code: 'BILL' })
    await billing.createSubscription(ws, { plan_code: 'pro' })
    await billing.cancelSubscription(ws, { reason: 'test' })
    await billing.initMigrationPayment(ws, { provider: 'tbank', bridgeId: 'bridge-1' })

    await media.listMediaGenerationJobs(ws, { limit: 3 })
    await media.startMediaGenerationJob(ws, { content_item_id: 'post-1', target: 'cover' })
    await media.getMediaGenerationJob(ws, 'media-job-1')

    await news.listNews({ limit: 2, offset: 1, query: 'release' })
    await news.getNewsItem('launch')
    await publicationTargets.listPublicationTargetProjections(ws, { limit: 4, offset: 2 })
    await publicationTargets.dispatchPublicationTarget(ws, 'target-1')
    await workspaceSettings.getWorkspaceSettings(ws)
    await workspaceSettings.updateWorkspaceSettings(ws, { image_style_prompt: 'Clean product image' })

    await agent.listAgentReviewQueue(ws)
    await agent.getAgentReviewItem(ws, 'review-1')
    await agent.resolveAgentReviewItem(ws, 'review-1', { action: 'approve' })
    await agent.listAgentRuns(ws)
    await agent.getAgentRun(ws, 'run-1')
    await agent.listAgentRunSteps(ws, 'run-1')
    await agent.createAgentRun(ws, { mode: 'topic_scout' })
    await agent.getAgentEditorTimeline(ws, 'post-1')
    await agent.createAgentEditorMessage(ws, 'post-1', { content: 'Improve this' })
    await agent.getPostPlatformPreviews(ws, { content_item_id: 'post-1' })
    await agent.getAgentCandidate(ws, 'candidate-1')
    await agent.listAgentTasks(ws)
    await agent.createAgentTask(ws, { mode: 'topic_scout' })
    await agent.pauseAgentTask(ws, 'task-1')
    await agent.resumeAgentTask(ws, 'task-1')
    await agent.deleteAgentTask(ws, 'task-1')
    await agent.runAgentTask(ws, 'task-1')
    await agent.getAgentAnalyticsOverview(ws)
    await agent.getAgentAnalyticsTimeseries(ws, { days: 7 })
    await agent.getAgentAnalyticsQuality(ws, { days: 7 })
    await agent.listAgentPolicies(ws)
    await agent.upsertAgentPolicy(ws, { mode: 'topic_scout' })
    await agent.getWorkspaceAgentPolicy(ws)
    await agent.upsertWorkspaceAgentPolicy(ws, { editor_instructions: 'Be concise' })
    await agent.getAgentEmbeddingsLifecycle(ws, { channelId: 'channel-1', channelLimit: 5, channelOffset: 1 })
    await agent.reindexAgentChannelEmbeddings(ws, 'channel-1', { reason: 'test' })
    await agent.rotateAgentChannelEmbeddings(ws, 'channel-1', { reason: 'test' })
    await agent.reindexAgentEmbeddingDrift(ws, { reason: 'test' })
    await agent.maintainAgentEmbeddings(ws, { limit: 10 })
    await agent.compactAgentEmbeddings(ws, { limit: 10 })
    await agent.cleanupAgentRuntime(ws, { limit: 10 })
  })

  expect(calls.some((call) => call.path.startsWith('/api/app/'))).toBe(false)
  const expectedCalls = [
    { method: 'GET', path: '/me', authorization: 'Bearer saas-token' },
    { method: 'GET', path: '/auth/providers' },
    { method: 'POST', path: '/auth/magic-link/request' },
    { method: 'PATCH', path: '/me' },
    { method: 'GET', path: '/workspaces/ws-1/posts?status=draft&limit=10&offset=5' },
    { method: 'POST', path: '/workspaces/ws-1/channel-registry' },
    { method: 'POST', path: '/workspaces/ws-1/connections/create' },
    { method: 'GET', path: '/workspaces/ws-1/bridges' },
    { method: 'PATCH', path: '/workspaces/ws-1/bridges/bridge-1' },
    { method: 'DELETE', path: '/workspaces/ws-1/bridges/bridge-1' },
    { method: 'POST', path: '/workspaces/ws-1/jobs/start' },
    { method: 'POST', path: '/workspaces/ws-1/billing/subscription/create' },
    { method: 'GET', path: '/workspaces/ws-1/media/generation-jobs?limit=3' },
    { method: 'GET', path: '/api/news?limit=2&offset=1&q=release' },
    { method: 'POST', path: '/workspaces/ws-1/core-publication-targets/target-1/dispatch' },
    { method: 'PUT', path: '/workspaces/ws-1/settings' },
    { method: 'POST', path: '/workspaces/ws-1/agent/runs' },
    { method: 'POST', path: '/workspaces/ws-1/posts/platform-previews' },
    { method: 'POST', path: '/workspaces/ws-1/agent/tasks/task-1/run' },
    { method: 'PUT', path: '/workspaces/ws-1/agent/workspace-policy' },
    { method: 'POST', path: '/workspaces/ws-1/agent/embeddings/maintenance' },
    { method: 'POST', path: '/workspaces/ws-1/agent/cleanup' },
  ]
  const missingCalls = expectedCalls.filter((expected) =>
    !calls.some((call) =>
      call.method === expected.method &&
      call.path === expected.path &&
      (expected.authorization == null || call.authorization === expected.authorization)
    )
  )
  expect(missingCalls).toEqual([])
})

test('storyboard changes only the selected illustration and preserves scene settings', async ({ page }) => {
  await mockSaasBff(page)
  const projectId = '00000000-0000-4000-8000-000000000091'
  const aid = '00000000-0000-4000-8000-000000000092'
  let assembled
  const scenes = [{ asset_id: aid, duration_seconds: 5, caption: 'Opening', kind: 'image', scene_id: 'opening', motion: 'none', image_prompt: 'An office' },
    { asset_id: aid, duration_seconds: 5, caption: 'Try it', kind: 'image', scene_id: 'ending', purpose: 'cta' }]
  let current = { version: 1, status: 'succeeded', mode: 'manual', stage: 'ready', language: 'en', scenes }
  const project = () => ({ id: projectId, brief: 'Story demo', current_version: current.version, current, revisions: [current] })
  await page.route('**/workspaces/ws-1/videos**', async (route) => {
    const path = new URL(route.request().url()).pathname
    const reply = (body) => route.fulfill({ contentType: 'application/json', body: JSON.stringify(body) })
    if (path.endsWith('/capabilities')) return reply({ enabled: true, generated_media: true, max_scenes: 8, max_upload_bytes: 67108864 })
    if (path.endsWith('/materials')) return reply({ items: [], folders: [], has_more: false })
    if (path.endsWith('/revisions')) { assembled = route.request().postDataJSON(); current = { ...current, version: 2, scenes: assembled.scenes, status: 'queued' } }
    return reply(project())
  })
  await page.addInitScript(() => { localStorage.setItem('postbridge_token', 'saas-token'); localStorage.setItem('postbridge.locale', 'en') })
  await page.goto(`/workspaces/ws-1/content/videos/${projectId}`)
  await expect(page.getByRole('combobox', { name: 'Image motion', exact: true }).first()).not.toBeVisible()
  await page.locator('.video-scenes > .video-library > summary').click()
  await page.getByRole('searchbox', { name: 'Find material' }).fill('office')
  await page.getByRole('searchbox', { name: 'Find material' }).press('Enter')
  expect(assembled).toBeUndefined()
  await page.locator('.video-scenes > .video-library > summary').click()
  await page.getByText('Scenes and settings', { exact: true }).click()
  await page.getByText('Scene editing and replacement', { exact: true }).first().click()
  await page.getByRole('combobox', { name: 'Image motion', exact: true }).first().selectOption('zoom_in')
  await page.getByRole('combobox', { name: 'Transition', exact: true }).first().selectOption('fade')
  await page.getByLabel('Generate a new AI illustration', { exact: true }).first().check()
  await page.getByRole('textbox', { name: 'Image description', exact: true }).fill('A calm blue office illustration')
  await page.getByRole('button', { name: 'Assemble video', exact: true }).click()
  await expect.poll(() => assembled?.scenes[0]?.regenerate_image).toBe(true)
  expect(assembled.scenes[0]).toMatchObject({ motion: 'zoom_in', transition: 'fade', scene_id: 'opening' })
  expect(assembled.scenes[1]).toMatchObject({ asset_id: aid, caption: 'Try it', scene_id: 'ending' })
  expect(assembled.scenes[1].regenerate_image).toBeUndefined()
})

test('assistant schedule card waits for explicit apply', async ({ page }) => {
  await mockSaasBff(page)
  const projectId = '00000000-0000-4000-8000-000000000093'
  let applied = 0
  let asked
  const current = { version: 1, status: 'succeeded', mode: 'manual', stage: 'ready', scenes: [], language: 'en' }
  await page.route('**/workspaces/ws-1/videos**', (route) => {
    const body = new URL(route.request().url()).pathname.endsWith('/capabilities') ? { enabled: true, max_scenes: 8 } : { id: projectId, brief: 'Weekly demo', current_version: 1, current, revisions: [current] }
    return route.fulfill({ contentType: 'application/json', body: JSON.stringify(body) })
  })
  await page.route('**/workspaces/ws-1/assistant/help', (route) => {
    asked = route.request().postDataJSON()
    return route.fulfill({ contentType: 'application/json', body: JSON.stringify({ conversation_id: 'schedule-card', message: 'Review this schedule.',
      video_action: { id: '42', kind: 'schedule', status: 'proposed', summary: { brief: 'Weekly demo', version: 1, frequency: 'daily', time: '09:00', timezone: 'Asia/Novosibirsk', max_units_per_run: 5000, max_units_per_month: 50000 } } }) })
  })
  await page.route('**/workspaces/ws-1/assistant/actions/42/apply', (route) => {
    applied++; return route.fulfill({ contentType: 'application/json', body: JSON.stringify({ route: `/workspaces/ws-1/content/videos/${projectId}` }) })
  })
  await page.addInitScript(() => { localStorage.setItem('postbridge_token', 'saas-token'); localStorage.setItem('postbridge.locale', 'en') })
  await page.goto(`/workspaces/ws-1/content/videos/${projectId}`)
  await page.getByRole('button', { name: 'Assistant', exact: true }).click()
  await expect(page.getByText('Proposed schedule', { exact: true })).toBeVisible()
  await expect(page.getByText('Every day · 09:00 · Asia/Novosibirsk', { exact: true })).toBeVisible()
  expect(applied).toBe(0); expect(asked.request_key).toBeTruthy()
  await page.getByRole('button', { name: 'Enable schedule', exact: true }).click()
  await expect.poll(() => applied).toBe(1)
  await expect(page.getByRole('button', { name: 'Applied', exact: true })).toBeDisabled()
})

for (const kind of ['video_generation', 'content_generation']) {
  test(`assistant ${kind} reviews the action without showing reserve or expense`, async ({ page }) => {
    await mockSaasBff(page)
    const projectId = '00000000-0000-4000-8000-000000000094'
    let applied = 0
    const current = { version: 1, status: 'succeeded', mode: 'manual', stage: 'ready', scenes: [], language: 'en' }
    await page.route('**/workspaces/ws-1/videos**', (route) => route.fulfill({ contentType: 'application/json', body: JSON.stringify(
      new URL(route.request().url()).pathname.endsWith('/capabilities') ? { enabled: true } : { id: projectId, brief: 'Product demo', current_version: 1, current, revisions: [current] }) }))
    await page.route('**/workspaces/ws-1/assistant/help', (route) => route.fulfill({ contentType: 'application/json', body: JSON.stringify({
      conversation_id: 'paid-card', message: 'Review the action.', video_action: { id: '44', kind, status: 'proposed',
        summary: { brief: 'Create a product demo', language: 'en', reserve_units: 10000, ...(kind === 'content_generation' ? { task: 'script' } : {}) } } }) }))
    await page.route('**/workspaces/ws-1/assistant/actions/44/apply', (route) => {
      applied++
      return route.fulfill({ contentType: 'application/json', body: JSON.stringify(kind === 'content_generation'
        ? { content_result: { text: 'Hook: show the finished video.', charged_units: 155, billing_pending: false } }
        : { route: `/workspaces/ws-1/content/videos/${projectId}`, video_update: { project_id: projectId, version: 2, status: 'queued' } }) })
    })
    await page.addInitScript(() => { localStorage.setItem('postbridge_token', 'saas-token'); localStorage.setItem('postbridge.locale', 'en') })
    await page.goto(`/workspaces/ws-1/content/videos/${projectId}`)
    await page.getByRole('button', { name: 'Assistant', exact: true }).click()
    await expect(page.getByText(/Generation reserve:|Support replies are free|preliminary reserve/)).toHaveCount(0)
    await expect(page.getByText('Language: en', { exact: true })).toBeVisible()
    expect(applied).toBe(0)
    await page.getByRole('button', { name: 'Generate', exact: true }).click()
    await expect.poll(() => applied).toBe(1)
    await expect(page.getByRole('button', { name: 'Applied', exact: true })).toBeDisabled()
    if (kind === 'content_generation') {
      await expect(page.getByText('Hook: show the finished video.', { exact: true })).toBeVisible()
      await expect(page.getByText(/AI units|Usage is being reconciled|155/)).toHaveCount(0)
    }
  })
}

test('video delivery reveals YouTube metadata on selection and reconciles the saved upload', async ({ page }, testInfo) => {
  await mockSaasBff(page)
  const postId = '00000000-0000-4000-8000-000000000091'
  let approved = false
  let reconciled = false
  let body
  const post = { id: postId, title: 'Clip', content_md: 'Exact description', status: 'draft', media_url: '/short.mp4', video_origin: { project_id: 'project', version: 1, output_url: '/short.mp4' } }
  const view = () => ({ enabled: true, snapshot_hash: 'a'.repeat(64), approval_id: approved ? 'approval' : null,
    snapshot: { version: 1, output_url: '/short.mp4', text: 'Clip\n\nExact description' },
    destinations: [{ id: 'youtube-channel', title: 'My channel', platform: 'youtube', format: 'short' }, { id: 'instagram-channel', title: 'My Instagram', platform: 'instagram', format: 'reel' }],
    targets: approved ? [{ id: 'target', title: 'My channel', platform: 'youtube', format: 'short', status: reconciled ? 'processing' : 'unknown' }] : [] })
  const reply = (route, value) => route.fulfill({ contentType: 'application/json', body: JSON.stringify(value) })
  await page.route('**/short.mp4', route => route.fulfill({ contentType: 'video/mp4', body: '' }))
  await page.route(`**/workspaces/ws-1/posts/${postId}`, route => reply(route, post))
  await page.route('**/workspaces/ws-1/videos/posts/**', route => {
    const path = new URL(route.request().url()).pathname
    if (path.endsWith('/approve')) { approved = true; body = route.request().postDataJSON() }
    if (path.endsWith('/reconcile')) reconciled = true
    return reply(route, view())
  })
  await page.addInitScript(() => { localStorage.setItem('postbridge_token', 'saas-token'); localStorage.setItem('postbridge.locale', 'en') })
  await page.goto(`/workspaces/ws-1/content/${postId}`)
  const card = page.getByRole('region', { name: 'Video delivery', exact: true })
  await card.getByRole('button', { name: 'Save and review delivery', exact: true }).click()
  await expect(card.getByLabel('Video title', { exact: true })).toHaveCount(0)
  await card.getByLabel('My channel · YouTube · Short', { exact: true }).check()
  await expect(card.getByLabel('Visibility', { exact: true })).toHaveValue('private')
  const confirm = card.getByRole('button', { name: 'Confirm and send', exact: true })
  await expect(confirm).toBeDisabled()
  await card.getByLabel('Video title', { exact: true }).fill('Approved YouTube title')
  await expect(confirm).toBeDisabled()
  await card.getByLabel('Video audience', { exact: true }).selectOption('false')
  await card.getByLabel('My Instagram · Instagram · Reel', { exact: true }).check()
  await page.setViewportSize({ width: 390, height: 844 })
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true)
  await card.screenshot({ path: testInfo.outputPath('youtube-video-options-mobile.png') })
  await confirm.click()
  expect(body.options).toEqual({ 'youtube-channel': { format: 'short', title: 'Approved YouTube title', visibility: 'private', made_for_kids: false, contains_synthetic_media: true }, 'instagram-channel': { format: 'reel' } })
  await card.getByRole('button', { name: 'Check existing upload', exact: true }).click()
  await expect(card.getByText('Platform is processing the video', { exact: false })).toBeVisible()
  await expect(card.getByRole('button', { name: 'Check existing upload', exact: true })).toHaveCount(0)
})

test('TikTok review has no default visibility and requires current creator settings and declarations', async ({ page }, testInfo) => {
  await mockSaasBff(page)
  const postId = '00000000-0000-4000-8000-000000000093'
  const coreId = '00000000-0000-4000-8000-000000000094'
  let body
  let creatorRequests = 0
  let approved = false
  const reply = (route, value) => route.fulfill({ contentType: 'application/json', body: JSON.stringify(value) })
  const view = () => ({ enabled: true, source_duration_seconds: 10, snapshot_hash: 'a'.repeat(64), approval_id: approved ? 'approval' : null,
    snapshot: { version: 1, output_url: '/short.mp4', text: 'Exact creator caption' }, destinations: [],
    bridges: [{ id: 'tiktok-bridge', channel_id: coreId, title: 'TikTok creator', platform: 'tiktok', format: 'tiktok', settings_hash: 'b'.repeat(64), options: { format: 'tiktok', contains_synthetic_media: true } }], targets: [] })
  await page.route('**/short.mp4', route => route.fulfill({ contentType: 'video/mp4', body: '' }))
  await page.route(`**/workspaces/ws-1/posts/${postId}`, route => reply(route, { id: postId, title: 'Clip', content_md: 'Exact creator caption', status: 'draft', media_url: '/short.mp4', video_origin: { version: 1, output_url: '/short.mp4' } }))
  await page.route('**/workspaces/ws-1/videos/posts/**', route => {
    if (new URL(route.request().url()).pathname.endsWith('/approve')) { approved = true; body = route.request().postDataJSON() }
    return reply(route, view())
  })
  await page.route(`**/videos/tiktok/channels/${coreId}/creator-info`, route => {
    creatorRequests += 1
    return reply(route, { creator_nickname: 'Current nickname', creator_username: 'creator', privacy_level_options: ['PUBLIC_TO_EVERYONE', 'SELF_ONLY'],
      max_video_post_duration_sec: 180, comment_disabled: false, duet_disabled: true, stitch_disabled: false, app_audited: true })
  })
  await page.addInitScript(() => { localStorage.setItem('postbridge_token', 'saas-token'); localStorage.setItem('postbridge.locale', 'en') })
  await page.goto(`/workspaces/ws-1/content/${postId}`)
  const card = page.getByRole('region', { name: 'Video delivery', exact: true })
  await card.getByRole('button', { name: 'Save and review delivery', exact: true }).click()
  await card.getByLabel('TikTok creator · TikTok · TikTok video', { exact: true }).check()
  await expect(card.getByText('Current nickname', { exact: true })).toBeVisible()
  const visibility = card.getByLabel('Visibility', { exact: true })
  await expect(visibility).toHaveValue('')
  await expect(card.getByLabel('Allow comments', { exact: false })).not.toBeChecked()
  await expect(card.getByLabel('Allow Duet', { exact: false })).toBeDisabled()
  const confirm = card.getByRole('button', { name: 'Confirm and send', exact: true })
  await expect(confirm).toBeDisabled()
  await visibility.selectOption('SELF_ONLY')
  await card.getByLabel('This video promotes a brand, product or service', { exact: true }).check()
  await expect(card.getByLabel('Branded content (another brand)', { exact: true })).toBeDisabled()
  await expect(confirm).toBeDisabled()
  await card.getByLabel('Your brand', { exact: true }).check()
  await expect(card.getByText("Your video will be labeled as 'Promotional content'.", { exact: true })).toBeVisible()
  await card.getByLabel('I have the rights to share this original video on TikTok.', { exact: true }).check()
  await card.getByLabel("By posting, you agree to TikTok's Music Usage Confirmation.", { exact: true }).check()
  await expect(confirm).toBeEnabled()
  await visibility.selectOption('PUBLIC_TO_EVERYONE')
  await card.getByLabel('Branded content (another brand)', { exact: true }).check()
  await expect(confirm).toBeDisabled()
  await expect(card.getByRole('option', { name: 'Only me', exact: true })).toHaveAttribute('disabled', '')
  await card.getByLabel("By posting, you agree to TikTok's Branded Content Policy and Music Usage Confirmation.", { exact: true }).check()
  await page.setViewportSize({ width: 390, height: 844 })
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true)
  await card.screenshot({ path: testInfo.outputPath('tiktok-per-post-review-mobile.png') })
  await confirm.click()
  expect(creatorRequests).toBe(1)
  expect(body).toMatchObject({ bridge_ids: ['tiktok-bridge'], expected_bridges: { 'tiktok-bridge': 'b'.repeat(64) },
    tiktok_options: { [coreId]: { privacy_level: 'PUBLIC_TO_EVERYONE', allow_comment: false, allow_duet: false, allow_stitch: false,
      commercial_content: true, brand_organic: true, branded_content: true, original_content_confirmed: true, music_usage_confirmed: true } } })
})

test('TikTok connects as a receiving channel with explicit policy acceptance', async ({ page }, testInfo) => {
  await mockSaasBff(page)
  await page.addInitScript(() => { localStorage.setItem('postbridge_token', 'saas-token'); localStorage.setItem('postbridge.locale', 'en') })
  await page.goto('/workspaces/ws-1/channels/add')
  await page.getByLabel('Platform', { exact: true }).selectOption('tiktok')
  const connect = page.getByRole('button', { name: 'Connect TikTok', exact: true })
  await expect(connect).toBeDisabled()
  await page.getByLabel(/I agree to the TikTok connection terms:/).check()
  await expect(connect).toBeEnabled()
  await page.screenshot({ path: testInfo.outputPath('tiktok-connection-policy.png'), fullPage: true })
})

test('YouTube connection requires policy acceptance before OAuth', async ({ page }, testInfo) => {
  await mockSaasBff(page)
  await page.addInitScript(() => { localStorage.setItem('postbridge_token', 'saas-token'); localStorage.setItem('postbridge.locale', 'en') })
  await page.goto('/workspaces/ws-1/channels/add')
  await page.getByLabel('Platform', { exact: true }).selectOption('youtube')
  const connect = page.getByRole('button', { name: 'Connect YouTube with Google', exact: true })
  await expect(connect).toBeDisabled()
  await expect(page.getByRole('link', { name: 'YouTube Terms', exact: true })).toHaveAttribute('href', 'https://www.youtube.com/t/terms')
  await page.getByRole('checkbox').check()
  await expect(connect).toBeEnabled()
  await page.getByRole('checkbox').uncheck()
  await expect(connect).toBeDisabled()
  await expect(page.getByLabel('Access token', { exact: true })).toHaveCount(0)
  await page.screenshot({ path: testInfo.outputPath('youtube-consent.png'), fullPage: true })
})

test('YouTube bridge configures the receiving side and can be edited from bridge settings', async ({ page }, testInfo) => {
  await mockSaasBff(page)
  let created
  let patched
  const registry = [
    { id: 'source', platform: 'postbridge', platform_channel_id: 'pb/ws-1', title: 'Editorial', can_read: true, can_write: false, live_sync_source_supported: true },
    { id: 'target', platform: 'youtube', platform_channel_id: 'UCtest', title: 'My YouTube', can_read: false, can_write: true, credentials_ref: 'core-youtube' },
  ]
  let bridge = { id: 'video-bridge', source_channel_id: 'source', target_channel_id: 'target', status: 'active', mode: 'live_sync', settings_json: {} }
  const reply = (route, data) => route.fulfill({ contentType: 'application/json', body: JSON.stringify(data) })
  await page.route('**/workspaces/ws-1/channel-registry', route => reply(route, { items: registry }))
  await page.route('**/workspaces/ws-1/dashboard/jobs', route => reply(route, { items: [] }))
  await page.route('**/workspaces/ws-1/onboarding/state', route => reply(route, null))
  await page.route('**/workspaces/ws-1/bridges', route => reply(route, { items: created ? [bridge] : [] }))
  await page.route('**/workspaces/ws-1/bridges/video-bridge', route => {
    patched = route.request().postDataJSON()
    bridge = { ...bridge, settings_json: { ...bridge.settings_json, video_delivery: patched.video_delivery } }
    return reply(route, bridge)
  })
  await page.route('**/workspaces/ws-1/connections/create', route => {
    created = route.request().postDataJSON()
    bridge.settings_json = { video_delivery: created.video_delivery }
    return reply(route, { bridge_id: bridge.id, job_id: null })
  })
  await page.addInitScript(() => { localStorage.setItem('postbridge_token', 'saas-token'); localStorage.setItem('postbridge.locale', 'en') })
  await page.goto('/workspaces/ws-1/migrate')
  await expect(page.locator('#target-channel-id')).toHaveValue('target')
  const create = page.getByRole('button', { name: 'Create bridge', exact: true })
  await expect(create).toBeDisabled()
  await expect(page.getByLabel('Visibility', { exact: true })).toHaveValue('private')
  await page.getByLabel('Video audience', { exact: true }).selectOption('false')
  await create.click()
  expect(created).toMatchObject({ source_platform: 'postbridge', target_platform: 'youtube', requested_limit: 0, target_credentials_id: 'core-youtube', video_delivery: { format: 'short', made_for_kids: false, visibility: 'private' } })
  await page.getByText('Bridge settings', { exact: true }).click()
  await expect(page.locator('.bridge-adaptation-settings')).toHaveCount(0)
  await expect(page.locator('.bridge-link-back-settings')).toHaveCount(0)
  await page.getByLabel('Visibility', { exact: true }).selectOption('unlisted')
  await page.getByRole('button', { name: 'Save video settings', exact: true }).click()
  expect(patched.video_delivery.visibility).toBe('unlisted')
  await expect(page.getByLabel('Visibility', { exact: true })).toHaveValue('unlisted')
  await page.screenshot({ path: testInfo.outputPath('youtube-bridge-settings.png'), fullPage: true })
})

test('studio delivery selects bridges and reviews receiving side settings without overriding them', async ({ page }) => {
  await mockSaasBff(page)
  const postId = '00000000-0000-4000-8000-000000000092'
  let body
  let approved = false
  const post = { id: postId, title: 'Clip title', content_md: 'Exact description', status: 'draft', media_url: '/short.mp4', video_origin: { project_id: 'project', version: 1, output_url: '/short.mp4' } }
  const view = () => ({ enabled: true, approval_id: approved ? 'approval' : null, snapshot_hash: 'a'.repeat(64),
    snapshot: { version: 1, output_url: '/short.mp4', text: 'Clip title\n\nExact description' },
    bridges: [{ id: 'bridge-youtube', title: 'My channel', platform: 'youtube', format: 'short', settings_hash: 'b'.repeat(64), options: { format: 'short', title: 'Clip title', visibility: 'private', made_for_kids: false } }],
    destinations: [{ id: 'unbridged', title: 'Must not be selectable', platform: 'youtube' }], targets: approved ? [{ id: 'paused-target', title: 'My channel', platform: 'youtube', format: 'short', status: 'failed', error_code: 'VIDEO_BRIDGE_UNAVAILABLE' }] : [] })
  const reply = (route, data) => route.fulfill({ contentType: 'application/json', body: JSON.stringify(data) })
  await page.route('**/short.mp4', route => route.fulfill({ contentType: 'video/mp4', body: '' }))
  await page.route(`**/workspaces/ws-1/posts/${postId}`, route => reply(route, post))
  await page.route('**/workspaces/ws-1/videos/posts/**', route => {
    if (new URL(route.request().url()).pathname.endsWith('/approve')) { body = route.request().postDataJSON(); approved = true }
    return reply(route, view())
  })
  await page.addInitScript(() => { localStorage.setItem('postbridge_token', 'saas-token'); localStorage.setItem('postbridge.locale', 'en') })
  await page.goto(`/workspaces/ws-1/content/${postId}`)
  const card = page.getByRole('region', { name: 'Video delivery', exact: true })
  await card.getByRole('button', { name: 'Save and review delivery', exact: true }).click()
  await expect(card.getByText('Send through bridges', { exact: true })).toBeVisible()
  await expect(card.getByText('Must not be selectable')).toHaveCount(0)
  await card.getByLabel('My channel · YouTube · Short', { exact: true }).check()
  await expect(card.getByRole('combobox')).toHaveCount(0)
  await expect(card.getByText('Private', { exact: false })).toBeVisible()
  await card.getByRole('button', { name: 'Confirm and send', exact: true }).click()
  expect(body).toEqual({ expected_snapshot: 'a'.repeat(64), bridge_ids: ['bridge-youtube'], expected_bridges: { 'bridge-youtube': 'b'.repeat(64) } })
  await expect(card.getByText('The bridge is paused, deleted or unavailable in this workspace.', { exact: true })).toBeVisible()
  await expect(card.getByRole('button', { name: 'Check existing upload', exact: true })).toHaveCount(0)
  await expect(card.getByRole('link', { name: 'Manage bridges', exact: true })).toBeVisible()
})

for (const kind of ['video_batch', 'video_delivery', 'material_edit', 'video_cancel', 'batch_cancel']) {
  test(`assistant ${kind} requires a readable explicit review`, async ({ page }, testInfo) => {
    await mockSaasBff(page)
    const projectId = '00000000-0000-4000-8000-000000000097'
    let applied = 0
    const current = { version: 2, status: 'succeeded', mode: 'manual', stage: 'ready', scenes: [], language: 'en',
      output_url: '/test-video.mp4', cover_url: '/test-cover.jpg' }
    await page.route('**/workspaces/ws-1/videos**', route => route.fulfill({ contentType: 'application/json', body: JSON.stringify(
      new URL(route.request().url()).pathname.endsWith('/capabilities') ? { enabled: true } : { id: projectId, brief: 'Product demo', current_version: 2, current, revisions: [current] }) }))
    const summary = { brief: 'Approved product caption', version: 2, count: 2, reserve_units: 20000, limit_units: 15000,
      variants: [{ language: 'en', voice: 'Charon', voice_style: 'warm' }], action: 'approve',
      destinations: [{ title: 'Test YouTube', platform: 'youtube' }], publish_at: '2026-12-01T09:00:00Z', timezone: 'Europe/Berlin',
      output_url: '/test-video.mp4', previous_name: 'Screenshot', previous_folder: 'Old', folder: 'Product' }
    await page.route('**/workspaces/ws-1/assistant/help', route => route.fulfill({ contentType: 'application/json', body: JSON.stringify({
      conversation_id: 'operations', message: 'Review this action.', video_action: { id: '47', kind, status: 'proposed', summary } }) }))
    await page.route('**/workspaces/ws-1/assistant/actions/47/apply', route => {
      applied++
      return route.fulfill({ contentType: 'application/json', body: JSON.stringify({ route: `/workspaces/ws-1/content/videos/${projectId}` }) })
    })
    await page.addInitScript(() => { localStorage.setItem('postbridge_token', 'saas-token'); localStorage.setItem('postbridge.locale', 'en') })
    await page.goto(`/workspaces/ws-1/content/videos/${projectId}`)
    await expect(page.getByRole('link', { name: 'Cover', exact: true })).toHaveAttribute('href', '/test-cover.jpg?download=1')
    await page.getByRole('button', { name: 'Assistant', exact: true }).click()
    const card = page.locator('.support-assistant-video-card')
    await expect(card).toContainText('Approved product caption')
    if (kind === 'video_delivery') {
      await expect(card).toContainText('Test YouTube')
      await expect(card).toContainText('Europe/Berlin')
      await expect(card).toContainText('Version 2')
    }
    if (kind === 'video_batch') {
      await expect(card).not.toContainText('15000')
      await expect(card).not.toContainText('20000')
    }
    expect(applied).toBe(0)
    if (kind === 'video_delivery') await card.screenshot({ path: testInfo.outputPath('assistant-exact-video-delivery.png') })
    await card.getByRole('button').click()
    await expect.poll(() => applied).toBe(1)
    await expect(card.getByRole('button', { name: 'Applied', exact: true })).toBeDisabled()
  })
}


for (const percent of [36, 0]) {
  test(`settings show only the remaining AI percentage (${percent}%)`, async ({ page }, testInfo) => {
    await mockSaasBff(page)
    await page.route('**/workspaces/ws-1/dashboard/summary', route => route.fulfill({ contentType: 'application/json',
      body: JSON.stringify({ billing: { plan_code: 'pro', subscription_status: 'active',
        ai_content_gitsell_tokens_used_month: percent ? 10 : 120,
        ai_content_gitsell_tokens_limit_month: 100, ai_content_budget_percent_remaining: percent,
        ai_gitsell_monthly_combined_pool: true }, totals: {} }) }))
    await page.addInitScript(() => {
      localStorage.setItem('postbridge_token', 'saas-token')
      localStorage.setItem('postbridge.locale', 'ru')
    })
    await page.goto('/')
    await page.locator('a[href="/workspaces/ws-1/settings"]').first().click()
    const meter = page.locator('.settings-token-meter')
    await expect(meter).toContainText(`Осталось ${percent}%`)
    await expect(meter).toContainText('Использование ИИ за месяц')
    await expect(meter.locator('.settings-token-meter-track > span')).toHaveAttribute('style', `width: ${percent}%;`)
    await expect(page.getByText('Внутренний учёт ИИ-расходов', { exact: true })).toHaveCount(0)
    if (percent === 36) {
      await page.getByRole('button', { name: 'Скрыть помощника', exact: true }).click()
      await expect(page.locator('.support-assistant-widget')).toHaveCount(0)
      await meter.screenshot({ path: testInfo.outputPath('ai-usage-settings.png') })
      await page.setViewportSize({ width: 390, height: 844 })
      await expect(meter).toBeVisible()
      await expect(meter.locator('strong')).toHaveCSS('white-space', 'nowrap')
      expect(await meter.evaluate(node => node.scrollWidth <= node.clientWidth)).toBe(true)
      await meter.screenshot({ path: testInfo.outputPath('ai-usage-settings-mobile.png') })
    }
    await page.goto('/workspaces/ws-1/content')
    await expect(page.locator('.settings-token-meter')).toHaveCount(0)
  })
}

const multiWorkspaceUser = { ...saasUser, workspaces: [
  saasUser.workspaces[0],
  { id: 'ws-2', name: 'Client Studio', role: 'member', plan_code: 'agency', subscription_status: 'active', can_manage_billing: false },
] }

async function mockWorkspaceSwitching(page, calls = []) {
  await mockSaasBff(page, calls)
  await page.route('**/me', route => route.fulfill({ contentType: 'application/json', body: JSON.stringify(multiWorkspaceUser) }))
  await page.route('**/workspaces/ws-2/**', route => {
    if (route.request().isNavigationRequest()) return route.continue()
    const path = new URL(route.request().url()).pathname
    calls.push({ path, method: route.request().method() })
    let response = { items: [], total: 0 }
    if (path.endsWith('/settings')) response = { image_style_prompt: 'Client style' }
    if (path.endsWith('/agent/workspace-policy')) response = { editor_instructions: 'Client instructions', search_instructions: '', preferred_domains: [], blocked_domains: [], blocked_url_patterns: [] }
    if (path.endsWith('/dashboard/summary')) response = { billing: { plan_code: 'agency', status: 'active', ai_content_tokens_limit_month: 100, ai_content_tokens_used_month: 64 }, totals: {} }
    return route.fulfill({ contentType: 'application/json', body: JSON.stringify(response) })
  })
  await page.addInitScript(() => { localStorage.setItem('postbridge_token', 'saas-token'); localStorage.setItem('postbridge.locale', 'en') })
}

async function switchToClient(page) {
  await page.locator('.workspace-switcher-trigger').click()
  await page.locator('.workspace-option').filter({ hasText: 'Client Studio' }).click()
}

test('create workspace uses the same request on retry, then switches to the new Free workspace', async ({ page }) => {
  await mockWorkspaceSwitching(page)
  const requests = []
  await page.route('**/me/workspaces', route => {
    expect(route.request().method()).toBe('POST')
    requests.push(route.request().postDataJSON())
    if (requests.length === 1) return route.abort('failed')
    return route.fulfill({ status: 201, json: {
      id: 'ws-new', name: requests[1].name, role: 'owner', plan_code: 'free',
      subscription_status: 'active', can_manage_billing: true,
    } })
  })
  await page.route('**/workspaces/ws-new/**', route => {
    if (route.request().isNavigationRequest()) return route.continue()
    return route.fulfill({ json: { items: [], total: 0 } })
  })
  await page.setViewportSize({ width: 390, height: 844 })
  await page.goto('/workspaces/ws-1/content/new')
  await page.locator('#title').fill('Unsaved title')
  await page.locator('.workspace-switcher-trigger').click()
  await page.getByRole('button', { name: 'Create workspace' }).click()
  const dialog = page.getByRole('dialog', { name: 'Create workspace' })
  const submit = dialog.getByRole('button', { name: 'Create', exact: true })
  await expect(dialog.getByLabel('Name')).toBeFocused()
  await expect(submit).toBeDisabled()
  await dialog.getByLabel('Name').fill('  New Studio  ')
  await submit.click()
  await expect(dialog.getByRole('alert')).toBeVisible()
  await submit.click()

  const unsaved = page.getByRole('dialog', { name: 'You have unsaved changes' })
  await expect(unsaved).toBeVisible()
  await expect(page.locator('#title')).toHaveValue('Unsaved title')
  await unsaved.getByRole('button', { name: 'Switch without saving' }).click()
  await expect(page).toHaveURL('/workspaces/ws-new/content')
  await page.locator('.workspace-switcher-trigger').click()
  await expect(page.locator('.workspace-option').filter({ hasText: 'New Studio' })).toContainText('Free · Owner')
  expect(requests).toHaveLength(2)
  expect(requests[0]).toEqual({ name: 'New Studio', request_id: expect.any(String) })
  expect(requests[1]).toEqual(requests[0])
})

test('mobile workspace header keeps switching visible and collapses navigation', async ({ page }, testInfo) => {
  await mockWorkspaceSwitching(page)
  await page.setViewportSize({ width: 390, height: 844 })
  await page.goto('/workspaces/ws-1/content')
  const header = page.locator('.app-header-top-left')
  const nav = header.getByRole('navigation')
  for (const width of [320, 390, 768, 960]) {
    await page.setViewportSize({ width, height: 844 })
    await expect(nav).toBeHidden()
    await expect(header.locator('.workspace-switcher-trigger')).toBeVisible()
    expect((await header.boundingBox()).height).toBeLessThanOrEqual(48)
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true)
  }
  await page.setViewportSize({ width: 390, height: 844 })
  await header.getByRole('button', { name: 'Open menu' }).click()
  await expect(nav.getByRole('link', { name: 'Settings', exact: true })).toBeVisible()
  await header.locator('.workspace-switcher-trigger').click()
  await expect(nav).toBeHidden()
  await page.locator('.workspace-option').filter({ hasText: 'Client Studio' }).click()
  await expect(page).toHaveURL('/workspaces/ws-2/content')
  await header.getByRole('button', { name: 'Open menu' }).click()
  await nav.getByRole('link', { name: 'Settings', exact: true }).click()
  await expect(page).toHaveURL('/workspaces/ws-2/settings')
  await expect(page.getByRole('heading', { name: 'Settings', exact: true })).toBeVisible()
  await expect(nav).toBeHidden()
  await page.locator('.app-header').screenshot({ path: testInfo.outputPath('mobile-workspace-header.png') })
})

test('workspace selector preserves settings and gives every member owner controls', async ({ page }, testInfo) => {
  const calls = []
  await mockWorkspaceSwitching(page, calls)
  await page.goto('/workspaces/ws-1/settings?checkout=old&billing=lava_return')
  await expect(page.getByRole('button', { name: 'Change plan', exact: true })).toBeVisible()
  await page.locator('.workspace-switcher-trigger').click()
  await expect(page.locator('.workspace-options')).toContainText('Pro · Owner')
  await expect(page.locator('.workspace-options')).toContainText('Agency · Owner')
  await page.screenshot({ path: testInfo.outputPath('workspace-switcher-desktop.png') })
  await page.locator('.workspace-option').filter({ hasText: 'Client Studio' }).click()
  await expect(page).toHaveURL('/workspaces/ws-2/settings')
  await expect(page.getByRole('button', { name: 'Change plan', exact: true })).toBeVisible()
  await expect(page.getByText('The workspace owner or admin manages its subscription.')).toHaveCount(0)
  await expect(page.locator('.settings-token-meter')).toContainText('36%')
  expect(calls.some(call => call.path === '/workspaces/ws-2/billing/history')).toBe(true)
  await page.setViewportSize({ width: 390, height: 844 })
  await page.locator('.workspace-switcher-trigger').click()
  await expect(page.locator('.workspace-options')).toBeVisible()
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true)
  await page.screenshot({ path: testInfo.outputPath('workspace-switcher-mobile.png') })
})

test('last workspace is account scoped while explicit payment links and other tabs keep their workspace', async ({ page, context }) => {
  await mockWorkspaceSwitching(page)
  let releaseCatalog
  const catalogGate = new Promise(resolve => { releaseCatalog = resolve })
  await page.route('**/billing/catalog', async route => {
    await catalogGate
    return route.fulfill({ contentType: 'application/json', body: JSON.stringify({ market: 'io', items: [{ code: 'pro', price_usd_minor: 12345 }] }) })
  })
  await page.goto('/workspaces/ws-1/content')
  await switchToClient(page)
  await expect(page).toHaveURL('/workspaces/ws-2/content')
  await page.goto('/settings')
  await expect(page).toHaveURL('/workspaces/ws-2/settings')
  await page.goto('/pricing')
  await expect(page.getByLabel('Subscription workspace')).toHaveValue('ws-2')
  await expect(page.locator('.pricing-card a').first()).toHaveAttribute('href', /\/workspaces\/ws-2\/settings\?billing=change-plan&plan=/)
  const other = await context.newPage()
  await mockWorkspaceSwitching(other)
  await other.goto('/workspaces/ws-1/settings?checkout=payment-one&billing=lava_return')
  await expect(other).toHaveURL('/workspaces/ws-1/settings?checkout=payment-one&billing=lava_return')
  await expect(page).toHaveURL('/pricing')
  releaseCatalog()
  await expect(page.locator('.pricing-price-line').filter({ hasText: '$123.45' })).toBeVisible()
  await expect(page.getByLabel('Subscription workspace')).toHaveValue('ws-2')
  await other.close()
})

test('switching from an unsaved post can stay or discard and drops the original object', async ({ page }) => {
  await mockWorkspaceSwitching(page)
  await page.goto('/workspaces/ws-1/content/new?source=old')
  await page.locator('#title').fill('Unsaved title')
  await switchToClient(page)
  const dialog = page.getByRole('dialog', { name: 'You have unsaved changes' })
  await expect(dialog).toBeVisible()
  await dialog.getByRole('button', { name: 'Stay here' }).click()
  await expect(page.locator('#title')).toHaveValue('Unsaved title')
  await switchToClient(page)
  await dialog.getByRole('button', { name: 'Switch without saving' }).click()
  await expect(page).toHaveURL('/workspaces/ws-2/content')
  await expect(page.locator('.workspace-switcher-trigger')).toContainText('Client Studio')
})

test('save and switch writes a draft only to its original workspace', async ({ page }) => {
  const calls = []
  await mockWorkspaceSwitching(page, calls)
  await page.route('**/workspaces/ws-1/posts', async route => {
    const payload = route.request().postDataJSON()
    calls.push({ path: '/workspaces/ws-1/posts', method: route.request().method(), payload })
    return route.fulfill({ contentType: 'application/json', body: JSON.stringify({ ...posts[0], ...payload, id: 'saved-draft' }) })
  })
  await page.goto('/workspaces/ws-1/content/new')
  await page.locator('#title').fill('Save before switching')
  await switchToClient(page)
  await page.getByRole('dialog').getByRole('button', { name: 'Save and switch' }).click()
  await expect(page).toHaveURL('/workspaces/ws-2/content')
  expect(calls).toContainEqual(expect.objectContaining({ path: '/workspaces/ws-1/posts', method: 'POST', payload: expect.objectContaining({ title: 'Save before switching', status: 'draft' }) }))
  expect(calls.some(call => call.path === '/workspaces/ws-2/posts' && call.method === 'POST')).toBe(false)
})

test('a failed draft save keeps the source workspace and the unsaved form', async ({ page }) => {
  await mockWorkspaceSwitching(page)
  await page.goto('/workspaces/ws-1/content/new')
  await page.locator('#title').fill('Keep this draft')
  await switchToClient(page)
  await page.getByRole('dialog').getByRole('button', { name: 'Save and switch' }).click()
  await expect(page.getByRole('dialog').getByRole('alert')).toContainText('Could not save')
  await expect(page).toHaveURL('/workspaces/ws-1/content/new')
  await expect(page.locator('#title')).toHaveValue('Keep this draft')
})

test('late billing responses cannot replace the destination workspace summary', async ({ page }) => {
  await mockWorkspaceSwitching(page)
  let release
  const gate = new Promise(resolve => { release = resolve })
  await page.route('**/workspaces/ws-1/dashboard/summary', async route => {
    await gate
    return route.fulfill({ contentType: 'application/json', body: JSON.stringify({ billing: { plan_code: 'pro' }, totals: {} }) }).catch(() => {})
  })
  await page.goto('/workspaces/ws-1/settings')
  await switchToClient(page)
  await expect(page).toHaveURL('/workspaces/ws-2/settings')
  await expect(page.locator('.plan-badge')).toHaveText('agency')
  release()
  await expect(page.locator('.plan-badge')).toHaveText('agency')
  await expect(page.locator('.workspace-switcher-trigger')).toContainText('Client Studio')
})

test('switching saves workspace instructions before leaving and blocks duplicate switches while saving', async ({ page }) => {
  await mockWorkspaceSwitching(page)
  const writes = []
  let release
  const gate = new Promise(resolve => { release = resolve })
  await page.route('**/workspaces/ws-1/settings', async route => {
    if (route.request().isNavigationRequest()) return route.continue()
    if (route.request().method() !== 'PUT') return route.fallback()
    writes.push({ path: new URL(route.request().url()).pathname, body: route.request().postDataJSON() })
    await gate
    return route.fulfill({ contentType: 'application/json', body: JSON.stringify(route.request().postDataJSON()) })
  })
  await page.goto('/workspaces/ws-1/settings')
  const imageStyle = page.locator('#workspace-image-style-prompt')
  await expect(imageStyle).toBeVisible()
  await imageStyle.fill('Original workspace style')
  await switchToClient(page)
  await page.getByRole('dialog').getByRole('button', { name: 'Save and switch' }).click()
  await expect(page.locator('.workspace-switcher-trigger')).toBeDisabled()
  release()
  await expect(page).toHaveURL('/workspaces/ws-2/settings')
  expect(writes).toEqual([{ path: '/workspaces/ws-1/settings', body: { image_style_prompt: 'Original workspace style' } }])
})

test('legacy payment return overrides the remembered workspace', async ({ page }) => {
  await mockWorkspaceSwitching(page)
  await page.addInitScript(() => localStorage.setItem('postbridge.workspace.user-1', 'ws-2'))
  await page.goto('/dashboard?workspace=ws-1&billing=migration_paid')
  await expect(page).toHaveURL('/workspaces/ws-1/channels?billing=migration_paid')
  await expect(page.locator('.workspace-switcher-trigger')).toContainText('Acme Workspace')
})


test('workspace switching keeps externally managed billing separate', async ({ page }) => {
  await mockWorkspaceSwitching(page)
  await page.route('**/workspaces/ws-1/dashboard/summary', route => route.fulfill({ contentType: 'application/json',
    body: JSON.stringify({ billing: { plan_code: 'pro', status: 'active', payment_provider: 'moysklad' }, totals: {} }) }))
  await page.goto('/workspaces/ws-1/settings?billing=change-plan&plan=agency')
  await expect(page.getByText('This workspace plan is managed in MoySklad. Change or cancel the subscription in its solutions catalog.')).toBeVisible()
  await expect(page.getByRole('button', { name: 'Change plan', exact: true })).toHaveCount(0)
  await expect(page.locator('.plan-list')).toHaveCount(0)
  await switchToClient(page)
  await expect(page).toHaveURL('/workspaces/ws-2/settings')
  await expect(page.getByRole('button', { name: 'Change plan', exact: true })).toBeVisible()
  await expect(page.getByText('This workspace plan is managed in MoySklad. Change or cancel the subscription in its solutions catalog.')).toHaveCount(0)
})

test.describe('connector catalog availability', () => {
  let server
  let serverUrl
  let cacheDir

  test.beforeAll(async () => {
    // The catalog is RU-only. Keep the existing IO smoke server and its cache separate.
    const { createServer } = await import('vite')
    cacheDir = await mkdtemp(join(tmpdir(), 'postbridge-connectors-ui-'))
    server = await createServer({
      root: fileURLToPath(new URL('../..', import.meta.url)),
      base: '/',
      cacheDir,
      logLevel: 'error',
      plugins: [{ name: 'no-live-connector-backend', configResolved(config) { config.server.proxy = undefined } }],
      define: {
        'import.meta.env.VITE_POSTBRIDGE_APP_MODE': JSON.stringify('saas'),
        'import.meta.env.VITE_POSTBRIDGE_PUBLIC_MARKET': JSON.stringify('ru'),
      },
      server: { host: '127.0.0.1', port: 0, hmr: false },
    })
    await server.listen()
    serverUrl = server.resolvedUrls.local[0]
  })

  test.afterAll(async () => {
    await server?.close()
    if (cacheDir) await rm(cacheDir, { recursive: true, force: true })
  })

  const app = (id, displayName, overrides = {}) => ({
    id, display_name: displayName, summary: 'A synthetic connector catalog entry.',
    status: 'available', implemented: true, connection_mode: 'provider_native',
    requires_paid_plan: false, enabled_for_workspace: true, uses_postbridge_mcp: false,
    free_drafts_per_month: 20, mvp_actions: ['create_draft'],
    documentation_url: `https://docs.example.test/${id}`, ...overrides,
  })

  async function mockCatalog(page, items, { locale = 'en', plan = 'free', installations = [] } = {}) {
    await mockSaasBff(page)
    const state = { items, installations }
    const calls = []
    await page.route('**/me', route => route.fulfill({ contentType: 'application/json', body: JSON.stringify({
      ...saasUser, workspaces: [{ ...saasUser.workspaces[0], plan_code: plan }],
    }) }))
    await page.route('**/workspaces/ws-1/dashboard/summary', route => route.fulfill({ contentType: 'application/json',
      body: JSON.stringify({ billing: { plan_code: plan, subscription_status: 'active' }, totals: {} }) }))
    await page.route('**/workspaces/ws-1/external-apps**', route => {
      const path = new URL(route.request().url()).pathname
      const method = route.request().method()
      const prefix = '/workspaces/ws-1/external-apps'
      const json = (body, status = 200) => route.fulfill({ status, contentType: 'application/json', body: JSON.stringify(body) })
      if (path === prefix) return json({ items: state.items, external_app_drafts_used_month: 3,
        external_app_drafts_limit_month: plan === 'free' ? 20 : null })
      if (path === `${prefix}/installations`) return json({ items: state.installations })
      calls.push({ path, method })
      if (method === 'DELETE') {
        state.installations = state.installations.map(item => ({ ...item, status: 'revoked' }))
        return json({ status: 'revoked' })
      }
      const item = state.items.find(item => path.startsWith(`${prefix}/${item.id}/`))
      if (!item) return json({ message: 'Unknown synthetic connector' }, 404)
      if (item.requires_paid_plan && plan === 'free') {
        return json({ message: 'A paid workspace plan is required.' }, 402)
      }
      if (path.endsWith('/connection')) return json({
        app_id: item.id, implemented: item.implemented, connection_type: item.uses_postbridge_mcp ? 'mcp' : 'oauth_discovery',
        manifest: { name: `Connection for ${item.display_name}`,
          ...(item.uses_postbridge_mcp ? { mcp: { server_url: 'https://mcp.example.test/' } } : {}) },
        external_app_drafts_used_month: 3, external_app_drafts_limit_month: plan === 'free' ? 20 : null,
      })
      if (path.endsWith('/install-intent')) return json({ app_id: item.id, state: `install-${item.id}`,
        postbridge_callback_url: '/synthetic-callback', requested_scopes: ['source:read'] })
      return json({ message: 'Unexpected synthetic connector request' }, 404)
    })
    await page.addInitScript(locale => {
      localStorage.setItem('postbridge_token', 'saas-token')
      localStorage.setItem('postbridge.locale', locale)
      localStorage.setItem('postbridge_support_assistant_hidden_ws-1', '1')
    }, locale)
    return { state, calls }
  }

  const card = (section, name) => section.locator('.status-row').filter({ hasText: name })
  const catalog = (page, heading = 'Ecosystem apps') => page.locator('.card').filter({
    has: page.getByRole('heading', { name: heading, exact: true }),
  })

  for (const locale of ['en', 'ru']) {
    test(`planned connectors stay visible without connection, quotas or actions (${locale})`, async ({ page }, testInfo) => {
      const copy = locale === 'ru'
        ? { heading: 'Экосистемные приложения', planned: 'Запланировано', connect: 'Подключение', install: 'Создать установку', docs: 'Документы', revoke: 'Отключить' }
        : { heading: 'Ecosystem apps', planned: 'Planned', connect: 'Connection', install: 'Create install', docs: 'Docs', revoke: 'Disconnect' }
      const { calls } = await mockCatalog(page, [
        app('planned-data', 'Planned data source', { implemented: false, connection_mode: 'planned',
          status: 'ready_for_dev', free_drafts_per_month: 0, mvp_actions: [], planned_actions: ['future_draft'] }),
        // Conflicting legacy display fields must not override implemented=false.
        app('planned-mcp', 'Planned MCP client', { implemented: false, connection_mode: 'planned',
          uses_postbridge_mcp: true, requires_paid_plan: true, enabled_for_workspace: false,
          mvp_actions: ['unavailable_action'], capabilities: ['unavailable_capability'] }),
      ], { locale, installations: [{ id: 'legacy-install', app_id: 'planned-data', external_account_name: 'Legacy account', status: 'active' }] })
      await page.setViewportSize({ width: 390, height: 844 })
      await page.goto(new URL('/workspaces/ws-1/settings', serverUrl).href)
      const section = catalog(page, copy.heading)
      for (const name of ['Planned data source', 'Planned MCP client']) {
        const entry = card(section, name)
        await expect(entry.locator('.plan-badge')).toHaveText(copy.planned)
        await expect(entry.locator('.plan-requested-badge')).toHaveCount(0)
        await expect(entry.getByRole('link', { name: copy.docs, exact: true })).toBeVisible()
      }
      await expect(section.getByRole('button', { name: copy.connect, exact: true })).toHaveCount(0)
      await expect(section.getByRole('button', { name: copy.install, exact: true })).toHaveCount(0)
      await expect(section).not.toContainText('unavailable_action')
      await expect(section).not.toContainText('unavailable_capability')
      await expect(section).not.toContainText('future_draft')
      await expect(section).not.toContainText(/drafts used this month|Использовано черновиков|Free: 20/)
      expect(calls).toEqual([])
      await section.screenshot({ path: testInfo.outputPath(`planned-connectors-${locale}.png`) })
      await section.getByRole('button', { name: copy.revoke, exact: true }).click()
      await expect(section.getByRole('button', { name: copy.revoke, exact: true })).toHaveCount(0)
      await expect(section).toContainText('planned-data · revoked')
      expect(calls).toEqual([{ path: '/workspaces/ws-1/external-apps/installations/legacy-install', method: 'DELETE' }])
    })
  }

  for (const plan of ['free', 'pro']) {
    test(`implemented connectors retain data, MCP and plan behavior (${plan})`, async ({ page }) => {
      const { calls } = await mockCatalog(page, [
        app('data-source', 'Data source'),
        app('paid-source', 'Paid source', { requires_paid_plan: true, enabled_for_workspace: plan !== 'free', free_drafts_per_month: 0 }),
        app('mcp-client', 'MCP client', { uses_postbridge_mcp: true, connection_mode: 'mcp_oauth', mvp_actions: ['list_workspaces'] }),
        app('moysklad-app', 'MoySklad catalog entry'),
      ], { plan })
      await page.goto(new URL('/workspaces/ws-1/settings', serverUrl).href)
      const section = catalog(page)
      const data = card(section, 'Data source')
      await expect(data).toContainText('Free: 20 drafts/mo')
      await expect(data).toContainText('Actions: create_draft')
      await data.getByRole('button', { name: 'Connection', exact: true }).click()
      await expect(section.getByText('Connection for Data source', { exact: true })).toBeVisible()
      await data.getByRole('button', { name: 'Create install', exact: true }).click()
      await expect(section.getByText('state: install-data-source', { exact: true })).toBeVisible()
      await expect(section).toContainText('Scopes: source:read')
      const paid = card(section, 'Paid source')
      await expect(paid.getByText('Paid plan', { exact: true })).toHaveCount(plan === 'free' ? 1 : 0)
      await paid.getByRole('button', { name: 'Connection', exact: true }).click()
      if (plan === 'free') await expect(section.locator('.error')).toContainText('A paid workspace plan is required.')
      else await expect(section.getByText('Connection for Paid source', { exact: true })).toBeVisible()
      const mcp = card(section, 'MCP client')
      await expect(mcp).toContainText('Actions: list_workspaces')
      await expect(mcp.getByRole('button', { name: 'Create install', exact: true })).toHaveCount(0)
      await mcp.getByRole('button', { name: 'Connection', exact: true }).click()
      await expect(section.getByRole('link', { name: 'Open MCP', exact: true }), JSON.stringify(calls)).toHaveAttribute('href', 'https://mcp.example.test/')
      const sharedBudget = card(section, 'MoySklad catalog entry')
      await expect(sharedBudget).toContainText('Shared workspace budget')
      await expect(sharedBudget).not.toContainText('Free: 20')
      await expect(sharedBudget.getByRole('link', { name: 'Open MoySklad', exact: true })).toBeVisible()
      await expect(sharedBudget.getByRole('button', { name: 'Create install', exact: true })).toHaveCount(0)
      expect(calls.map(call => call.path)).toEqual([
        '/workspaces/ws-1/external-apps/data-source/connection',
        '/workspaces/ws-1/external-apps/data-source/install-intent',
        '/workspaces/ws-1/external-apps/paid-source/connection',
        '/workspaces/ws-1/external-apps/mcp-client/connection',
      ])
      if (plan === 'free') await expect(section).toContainText('External app drafts used this month: 3 of 20.')
      await expect(page.getByRole('button', { name: 'Change plan', exact: true })).toBeVisible()
    })
  }

  test('refreshing a connector to planned hides stale connection and install details but preserves revocation', async ({ page }) => {
    const { state, calls } = await mockCatalog(page, [
      app('data-source', 'Data source'),
      app('mcp-client', 'MCP client', { uses_postbridge_mcp: true, connection_mode: 'mcp_oauth' }),
    ], { installations: [{ id: 'legacy-install', app_id: 'data-source', external_account_name: 'Legacy account', status: 'active' }] })
    await page.goto(new URL('/workspaces/ws-1/settings', serverUrl).href)
    const section = catalog(page)
    await card(section, 'Data source').getByRole('button', { name: 'Create install', exact: true }).click()
    await expect(section.getByText('state: install-data-source', { exact: true })).toBeVisible()
    await card(section, 'MCP client').getByRole('button', { name: 'Connection', exact: true }).click()
    await expect(section.getByRole('link', { name: 'Open MCP', exact: true })).toBeVisible()
    state.items = state.items.map(item => ({ ...item, implemented: false, connection_mode: 'planned' }))
    await section.getByRole('button', { name: 'Refresh', exact: true }).click()
    await expect(section.locator('.plan-badge')).toHaveText(['Planned', 'Planned'])
    await expect(section.getByRole('button', { name: 'Connection', exact: true })).toHaveCount(0)
    await expect(section.getByRole('button', { name: 'Create install', exact: true })).toHaveCount(0)
    await expect(section.getByRole('link', { name: 'Open MCP', exact: true })).toHaveCount(0)
    await expect(section).not.toContainText('Connection for MCP client')
    await expect(section).not.toContainText('state: install-data-source')
    await expect(section).not.toContainText('External app drafts used this month')
    await expect(section.getByRole('button', { name: 'Disconnect', exact: true })).toBeVisible()
    expect(calls).toHaveLength(2)
    await section.getByRole('button', { name: 'Disconnect', exact: true }).click()
    await expect(section).toContainText('data-source · revoked')
    expect(calls[2]).toEqual({ path: '/workspaces/ws-1/external-apps/installations/legacy-install', method: 'DELETE' })
  })
})

// Public article consumers must remain safe even when an API response bypasses
// the RSS sanitizer. HTTPS attachment fixtures do not contact real media stores.
const articleImageUrl = 'https://media.postbridge.ru/core/media/00000000-0000-4000-8000-000000000001'
const articleVideoUrl = 'https://media.postbridge.ru/core/media/00000000-0000-4000-8000-000000000002'
const articleUnknownUrl = 'https://media.postbridge.ru/core/media/00000000-0000-4000-8000-000000000003?label=photo.jpg'
const articleSignedUrl = 'https://postbridge.ru/core/media/00000000-0000-4000-8000-000000000004?key=a%2Fb&signature=x%2By'

async function mockArticleApi(page, locale, items) {
  const mediaRequests = [], navigations = [], errors = []
  const { readFile } = await import('node:fs/promises')
  const jpeg = await readFile(new URL('../../public/demo/coffee-cover.jpg', import.meta.url))
  page.on('pageerror', error => errors.push(error.message))
  page.on('request', request => { if (request.isNavigationRequest() && request.frame() === page.mainFrame()) navigations.push(request.url()) })
  await page.addInitScript(locale => { localStorage.setItem('postbridge.locale', locale); window.__articleXss = 0 }, locale)
  await page.route('**/*', async route => {
    const request = route.request(), url = new URL(request.url())
    if (request.isNavigationRequest()) return route.continue()
    const json = body => route.fulfill({ contentType: 'application/json', body: JSON.stringify(body) })
    if (url.hostname === 'media.postbridge.ru' || url.hostname.endsWith('.invalid')) {
      mediaRequests.push({ url: request.url(), method: request.method() })
      return request.url() === articleImageUrl
        ? route.fulfill({ contentType: 'image/jpeg', body: jpeg })
        : route.fulfill({ status: 404, body: '' })
    }
    if (url.pathname === '/api/app/runtime-config') return json({ app_mode: 'saas', i18n: { default_locale: locale } })
    if (url.pathname === '/api/connectors') return json({ schema_version: 1, deployment: 'io', items: [] })
    if (url.pathname === '/api/news') return json({ items, total: items.length, source_url: null })
    if (url.pathname.startsWith('/api/news/')) return json({ item: items.find(item => item.slug === decodeURIComponent(url.pathname.split('/').pop())), source_url: null })
    return route.continue()
  })
  return { mediaRequests, navigations, errors }
}

for (const locale of ['ru', 'en']) {
  test(`news articles ${locale}: SPA links, declared JPEG and attachment fallbacks`, async ({ page }) => {
    const base = { summary: 'Article summary', published_at: '2026-11-13T00:00:00Z', content_text: 'Legacy plain text <b>stays text</b>' }
    const items = [
      { ...base, slug: 'declared-image', title: 'Declared JPEG', media_url: articleImageUrl, media_type: 'image/jpeg', content_html: `Rich &lt;text&gt; <a href="${articleSignedUrl.replaceAll('&', '&amp;')}" rel="noopener noreferrer">Signed attachment</a><br />Second line` },
      { ...base, slug: 'declared-video', title: 'Declared MP4', media_url: articleVideoUrl, media_type: 'video/mp4' },
      { ...base, slug: 'unknown-media', title: 'Unknown MIME', media_url: articleUnknownUrl, media_type: 'application/octet-stream' },
      { ...base, slug: 'legacy-article', title: 'Legacy article', media_url: articleImageUrl + '?legacy=1' },
    ]
    const observed = await mockArticleApi(page, locale, items)
    const readMore = locale === 'ru' ? 'Читать полностью' : 'Read more'
    const openVideo = locale === 'ru' ? 'Открыть видео' : 'Open video'
    const openFile = locale === 'ru' ? 'Открыть файл' : 'Open file'
    await page.setViewportSize({ width: 390, height: 844 })
    await page.goto('/home')
    await expect(page.locator('.news-card')).toHaveCount(4)
    await page.locator('.news-card-media').scrollIntoViewIfNeeded()
    await expect.poll(() => page.locator('.news-card-media').evaluate(image => image.complete && image.naturalWidth > 0)).toBe(true)
    await expect(page.locator('.news-card-media')).toHaveCount(1)
    await expect(page.locator('.news-card').getByRole('link', { name: openVideo })).toHaveCount(1)
    await expect(page.locator('.news-card').getByRole('link', { name: openFile })).toHaveCount(2)
    await page.evaluate(() => { window.__articleNavigationMarker = 'same document' })
    await page.getByRole('link', { name: locale === 'ru' ? 'Все новости' : 'All news', exact: true }).click()
    await expect(page).toHaveURL(/\/news$/)
    await expect(page.locator('.news-card')).toHaveCount(4)
    await expect(page.locator('.news-card-media')).toHaveCount(1)
    await page.locator('.news-card').filter({ hasText: 'Declared JPEG' }).getByRole('link', { name: readMore }).click()
    await expect(page).toHaveURL(/\/news\/declared-image$/)
    await expect(page.locator('.news-detail-body')).toContainText('Rich <text>')
    await expect(page.locator('.news-detail-body a')).toHaveAttribute('href', articleSignedUrl)
    await expect(page.locator('.news-detail-body a')).toHaveAttribute('rel', 'noopener noreferrer')
    await expect(page.locator('.news-detail-body br')).toHaveCount(1)
    await expect(page.locator('.news-detail-media')).toHaveAttribute('src', articleImageUrl)
    for (const [slug, title, label, url] of [
      ['declared-video', 'Declared MP4', openVideo, articleVideoUrl],
      ['unknown-media', 'Unknown MIME', openFile, articleUnknownUrl],
      ['legacy-article', 'Legacy article', openFile, articleImageUrl + '?legacy=1'],
    ]) {
      await page.locator('.news-detail > a').click()
      await page.locator('.news-card').filter({ hasText: title }).getByRole('link', { name: readMore }).click()
      await expect(page).toHaveURL(new RegExp(`/news/${slug}$`))
      await expect(page.locator('.news-detail article').getByRole('link', { name: label })).toHaveAttribute('href', url)
      await expect(page.locator('.news-detail-media, .news-detail video')).toHaveCount(0)
      await expect(page.locator('.news-detail-body')).toHaveText(base.content_text)
      await expect(page.locator('.news-detail-body b')).toHaveCount(0)
    }
    expect(await page.evaluate(() => window.__articleNavigationMarker)).toBe('same document')
    expect(observed.navigations).toHaveLength(1)
    expect(observed.mediaRequests.every(request => request.url === articleImageUrl && request.method === 'GET')).toBe(true)
    expect(observed.errors).toEqual([])
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true)
  })

  test(`news articles ${locale}: hostile and malformed API never creates active HTML or unsafe URLs`, async ({ page }) => {
    const fallback = 'Plain fallback <img onerror="window.__articleXss=1">'
    const items = [
      { slug: 'hostile-markup', title: 'Hostile', content_text: fallback, content_html: '<img src="https://attacker.invalid/pixel" onerror="window.__articleXss=1"><script>window.__articleXss=1</script>', media_url: 'javascript:window.__articleXss=1', media_type: 'image/jpeg' },
      { slug: 'unsafe-anchor', title: 'Unsafe link', content_text: fallback, content_html: '<a href="https://user:secret@example.test/file" rel="noopener noreferrer">Rejected credentials</a>', media_url: '//attacker.invalid/file', media_type: 'image/png' },
      { slug: 'bad-fields', title: 'Malformed fields', content_text: fallback, content_html: { html: '<svg onload="window.__articleXss=1">' }, media_url: { url: articleImageUrl }, media_type: ['image/jpeg'] },
      { slug: 'escaped-markup', title: 'Escaped markup', content_text: fallback, content_html: '&lt;img src=&quot;https://attacker.invalid/pixel&quot; onerror=&quot;window.__articleXss=1&quot;&gt;', media_url: 'https://user@example.test/file', media_type: 'image/jpeg' },
    ]
    const observed = await mockArticleApi(page, locale, items)
    for (const item of items) {
      await page.goto(`/news/${item.slug}`)
      await expect(page.locator('.news-detail-title')).toHaveText(item.title)
      await expect(page.locator('.news-detail-body a, .news-detail-body img, .news-detail-body script, .news-detail-body iframe, .news-detail-body svg, .news-detail-body style, .news-detail-body object')).toHaveCount(0)
      await expect(page.locator('.news-detail-media, .news-attachment-link')).toHaveCount(0)
      if (['hostile-markup', 'bad-fields'].includes(item.slug)) await expect(page.locator('.news-detail-body')).toHaveText(fallback)
      expect(await page.evaluate(() => window.__articleXss)).toBe(0)
    }
    expect(observed.mediaRequests).toEqual([])
    expect(observed.errors).toEqual([])
  })
}

test('news articles reject URL tricks and use only declared allowlisted image MIME', async ({ page }) => {
  await mockArticleApi(page, 'en', [])
  await page.goto('/home')
  const result = await page.evaluate(async () => {
    const { safeNewsHttpsUrl, newsMedia, newsRichParts, newsDestination } = await import('/src/adapters/newsPresentation.js')
    const unsafe = ['javascript:alert(1)', 'java\nscript:alert(1)', 'data:image/svg+xml,evil', '//example.test/file', '/relative/file', 'example.test/file', 'https://user:pass@example.test/file', 'https://@example.test/file', 'https://example.test/\nfile', 'https://example.test\\@evil.test/', 'https://example.test:bad/file', 'https://example.test/"x', {}, null]
    return {
      unsafe: unsafe.map(safeNewsHttpsUrl),
      encoded: safeNewsHttpsUrl('https://example.test/core/media/uuid?key=a%2Fb&sig=x%2By'),
      media: ['image/jpeg', 'image/png', 'image/gif', 'image/webp', 'image/avif', 'video/mp4', 'application/octet-stream', 'image/svg+xml', 'IMAGE/JPEG', 'image/jpeg; charset=utf-8', null, {}].map(media_type => newsMedia({ media_url: 'https://example.test/extensionless?name=image.jpg', media_type })?.kind),
      malformed: ['<svg><a href="https://example.test">x</a></svg>', '<a href="https://example.test" onclick="evil()">x</a>', '<br onload="evil()">', '<a href="https://example.test" rel="noopener noreferrer">unclosed', ['array'], {}].map(newsRichParts),
      unsafeLink: newsRichParts('<a href="java&#115;cript:alert(1)" rel="noopener noreferrer">plain label</a>'),
      destinations: ['javascript:alert(1)', '//example.test', '/relative', 'https://user:pass@example.test'].map(link => newsDestination({ link })),
    }
  })
  expect(result.unsafe.every(value => value === null)).toBe(true)
  expect(result.encoded).toBe('https://example.test/core/media/uuid?key=a%2Fb&sig=x%2By')
  expect(result.media).toEqual(['image', 'image', 'image', 'image', 'image', 'video', 'file', 'file', 'file', 'file', 'file', 'file'])
  expect(result.malformed.every(value => value === null)).toBe(true)
  expect(result.unsafeLink).toEqual([{ kind: 'text', text: 'plain label' }])
  expect(result.destinations).toEqual([null, null, null, null])
})

// Public hosted descriptors stay separate from private owner inventory.
const metaPublicProviderCatalog = {
  service: {"name": "Postbridge.io", "canonical_url": "https://postbridge.io"},
  items: [
    {"id": "telegram", "display_name": "Telegram", "presentation_role": "direct_publication", "detail_path": "/platforms/telegram", "status": "available"},
    {"id": "facebook", "display_name": "Facebook Pages", "presentation_role": "direct_publication", "detail_path": "/platforms/facebook", "status": "available"},
    {"id": "instagram", "display_name": "Instagram", "presentation_role": "direct_publication", "detail_path": "/platforms/instagram", "status": "available"},
    {"id": "youtube", "display_name": "YouTube", "presentation_role": "video_publication", "detail_path": "/platforms/youtube", "status": "available"},
    {"id": "tiktok", "display_name": "TikTok", "presentation_role": "video_publication", "detail_path": "/platforms/tiktok", "status": "available"},
    {"id": "x", "display_name": "X", "presentation_role": "direct_publication", "detail_path": "/platforms/x", "status": "available"},
    {"id": "linkedin", "display_name": "LinkedIn", "presentation_role": "direct_publication", "detail_path": "/platforms/linkedin", "status": "available"},
    {"id": "bluesky", "display_name": "Bluesky", "presentation_role": "direct_publication", "detail_path": "/platforms/bluesky", "status": "available"},
    {"id": "mastodon", "display_name": "Mastodon", "presentation_role": "direct_publication", "detail_path": "/platforms/mastodon", "status": "available"},
    {"id": "vk", "display_name": "VK", "presentation_role": "direct_publication", "detail_path": "/platforms/vk", "status": "available"},
    {"id": "zen", "display_name": "Dzen", "presentation_role": "rss_import_or_feed", "detail_path": "/platforms/zen", "status": "available"},
    {"id": "rss", "display_name": "RSS", "presentation_role": "rss_import_or_feed", "detail_path": "/platforms/rss", "status": "available"},
    {"id": "postbridge", "display_name": "Postbridge", "presentation_role": "internal_source", "detail_path": "/platforms/postbridge", "status": "available"},
  ],
}

// Owner inventory is deliberately separate from workspace publication registries.
const metaInventory = (items = [], next_cursor = null) => ({ schema_version: 1, scope: 'owner_inventory', items, next_cursor })
const metaRow = (id, values = {}) => ({ id, platform: 'facebook', platform_channel_id: '00012345678901234567890', title: 'Saved page', state: 'pending', usable: false, ...values })
const metaOwner = user_id => {
  const { id, ...profile } = saasUser
  return { ...profile, user_id, current_workspace_id: null, workspaces: [] }
}
const metaCards = page => page.locator('[data-meta-connection-id]')
const deferredMeta = () => { let resolve; const promise = new Promise(done => { resolve = done }); return { promise, resolve } }

async function mockMetaOwner(page, { locale = 'en', theme = 'dark', ignoreAbort = false } = {}) {
  const state = { users: { 'owner-a': metaOwner('owner-a'), 'owner-b': metaOwner('owner-b') }, calls: [], publicCalls: [], errors: [],
    result: metaInventory([metaRow('native-a')]), inventory: null, me: null }
  page.on('pageerror', error => state.errors.push(error.message))
  await page.addInitScript(({ locale, theme, ignoreAbort }) => {
    localStorage.setItem('postbridge_token', 'owner-a')
    localStorage.setItem('postbridge.locale', locale)
    localStorage.setItem('postbridge.theme', theme)
    if (ignoreAbort) {
      // Exercise the stale-result guard even if a transport ignores cancellation.
      const nativeFetch = window.fetch
      window.fetch = (input, options) => nativeFetch(input, String(input).includes('/me/meta-connections') ? { ...options, signal: undefined } : options)
    }
  }, { locale, theme, ignoreAbort })
  await page.route('**/*', async route => {
    const request = route.request(), url = new URL(request.url()), path = url.pathname
    if (request.isNavigationRequest()) return route.continue()
    const json = (body, status = 200) => route.fulfill({ status, contentType: 'application/json', body: JSON.stringify(body) })
    const actor = (request.headers().authorization || '').replace(/^Bearer /, '')
    if (path === '/me/meta-connections') {
      state.calls.push({ path, method: request.method(), query: [...url.searchParams], actor, headers: request.headers() })
      return state.inventory ? state.inventory({ route, request, url, actor, json }) : json(state.result)
    }
    if (path === '/me') return state.me ? state.me({ actor, json }) : json(state.users[actor] || {}, state.users[actor] ? 200 : 401)
    if (path === '/api/app/runtime-config') return json({ app_mode: 'saas', i18n: { default_locale: locale } })
    if (path === '/api/news') return json({ items: [], source_url: null })
    if (path === '/api/connectors') return json({ schema_version: 1, deployment: 'io', items: [] })
    if (path === '/api/providers') {
      state.publicCalls.push({ path, method: request.method(), query: [...url.searchParams], authorization_present: Boolean(request.headers().authorization), cookie_present: Boolean(request.headers().cookie) })
      return json(metaPublicProviderCatalog)
    }
    if (path === '/auth/providers') return json({ providers: [{ id: 'email', label: 'Email', type: 'magic_code' }] })
    if (['fetch', 'xhr'].includes(request.resourceType()) && !path.startsWith('/src/') && !path.startsWith('/node_modules/') && !path.startsWith('/@')) {
      state.calls.push({ path, method: request.method(), actor })
      return json({ code: 'UNEXPECTED_TEST_API' }, 404)
    }
    return route.continue()
  })
  return state
}

for (const locale of ['en', 'ru']) {
  test(`Meta owner inventory ${locale}: workspace entry and legacy link with stable native IDs and local marks`, async ({ page, context }, testInfo) => {
    const theme = locale === 'en' ? 'light' : 'dark'
    const state = await mockMetaOwner(page, { locale, theme })
    const hostile = '<img src="https://attacker.invalid/x" onerror="alert(1)">'
    state.result = metaInventory([metaRow('native-a'), metaRow('native-b', { title: hostile }), metaRow('native-c', { platform: 'instagram', title: 'Instagram account', state: 'reconnect_required' })])
    await page.goto('/home')
    await expect(page.locator('#platforms [data-provider-id]')).toHaveCount(13)
    await page.locator('.public-nav').getByRole('link', { name: locale === 'en' ? 'Log in' : 'Войти', exact: true }).click()
    await expect(page).toHaveURL(/\/settings$/)
    await expect(page.getByRole('button', { name: locale === 'en' ? 'Create workspace' : 'Создать воркспейс', exact: true })).toBeVisible()
    expect(state.calls).toEqual([])
    await page.goto('/settings/meta-connections')
    await expect(page).toHaveURL(/\/settings\/meta-connections$/)
    await expect(metaCards(page)).toHaveCount(3)
    await expect(page.getByRole('heading', { name: locale === 'en' ? 'Meta connections' : 'Подключения Meta', exact: true })).toBeVisible()
    await expect(metaCards(page).nth(1).getByRole('heading')).toHaveText(hostile)
    await expect(metaCards(page).locator('img:not([src$="facebook.svg"]):not([src$="instagram.svg"]), script, iframe, input, select')).toHaveCount(0)
    const expectedNames = locale === 'en' ? ['Checking connection', 'Checking connection', 'Access confirmation needed'] : ['Проверяется', 'Проверяется', 'Нужно подтверждение доступа']
    await expect(metaCards(page).locator('strong')).toHaveText(expectedNames)
    await expect.poll(() => metaCards(page).locator('img').evaluateAll(images => images.every(image => image.complete && image.naturalWidth > 0 && getComputedStyle(image).objectFit === 'contain' && image.alt === ''))).toBe(true)
    expect(await metaCards(page).locator('img').evaluateAll(images => images.every(image => new URL(image.src).pathname.startsWith('/assets/platforms/')))).toBe(true)
    await expect(page.locator('.workspace-switcher')).toHaveCount(0)
    await expect(page.getByRole('button', { name: locale === 'en' ? 'Create workspace' : 'Создать воркспейс', exact: true })).toBeVisible()
    await expect(page.locator('.app-nav a[href="/settings/meta-connections"]')).toHaveCount(0)
    for (const row of await metaCards(page).all()) await row.locator('summary').click()
    await expect(metaCards(page).nth(0)).toContainText('native-a')
    await expect(metaCards(page).nth(1)).toContainText('native-b')
    await expect(metaCards(page).nth(0).locator('dd').nth(1)).toHaveText('00012345678901234567890')
    await context.grantPermissions(['clipboard-read', 'clipboard-write'])
    await metaCards(page).nth(0).getByRole('button', { name: locale === 'en' ? 'Copy connection ID' : 'Скопировать ID подключения', exact: true }).click()
    await expect.poll(() => page.evaluate(() => navigator.clipboard.readText())).toBe('native-a')
    await expect(page.getByRole('link', { name: locale === 'en' ? 'Support' : 'Поддержка', exact: true })).toHaveAttribute('href', /^mailto:/)
    await page.screenshot({ path: testInfo.outputPath(`meta-${locale}-${theme}-desktop.png`), fullPage: true })
    await page.setViewportSize({ width: locale === 'ru' ? 320 : 390, height: 844 })
    await expect(page.getByRole('button', { name: locale === 'en' ? 'Open menu' : 'Открыть меню', exact: true })).toHaveAttribute('aria-expanded', 'false')
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true)
    await page.screenshot({ path: testInfo.outputPath(`meta-${locale}-${theme}-mobile.png`), fullPage: true })
    await page.getByRole('button', { name: locale === 'en' ? 'Open menu' : 'Открыть меню', exact: true }).click()
    await expect(page.locator('.app-nav a[href="/settings/meta-connections"]')).toHaveCount(0)
    expect(state.calls.every(call => call.path === '/me/meta-connections' && call.method === 'GET' && call.actor === 'owner-a' && JSON.stringify(call.query) === JSON.stringify([['limit', '50']]))).toBe(true)
    expect(state.publicCalls.length).toBeGreaterThan(0)
    expect(state.publicCalls.every(call => call.path === '/api/providers' && call.method === 'GET' && call.query.length === 0 && !call.authorization_present && !call.cookie_present)).toBe(true)
    expect(state.errors).toEqual([])
  })
}

const metaTestDisabled = new Set(String(process.env.VITE_POSTBRIDGE_DISABLED_PLATFORMS || '')
  .split(/[;,]/).map(platform => platform.trim().toLowerCase()))

async function mockMetaChannelPage(page, options, platform) {
  const state = await mockMetaOwner(page, options)
  state.users['owner-a'] = { ...metaOwner('owner-a'), workspaces: saasUser.workspaces }
  const channel = { id: 'my-meta-channel', user_id: 'owner-a', platform, title: 'Studio channel',
    platform_channel_id: '17841400000000000129', status: 'active', can_read: false, can_write: true,
    credentials_ref: 'fixture-private-credential', core_channel_id: 'fixture-private-core',
  }
  const path = '/workspaces/ws-1/channels'
  const registry = '/workspaces/ws-1/channel-registry'
  const requests = []
  await page.route(/\/workspaces\/ws-1\/(?:channel-registry(?:\/[^/?]+)?|dashboard\/(?:summary|jobs)|onboarding\/state|bridges)$/, route => {
    if (route.request().isNavigationRequest()) return route.fallback()
    const request = route.request()
    const { pathname } = new URL(request.url())
    const method = request.method()
    requests.push({ path: pathname, method })
    if (pathname === registry) return route.fulfill({ json: { items: [channel] } })
    if (pathname === registry + '/' + channel.id && method === 'PATCH') {
      expect(request.postDataJSON()).toEqual({ title: 'Updated channel', can_read: false, can_write: true })
      return route.fulfill({ json: { ...channel, title: 'Updated channel' } })
    }
    if (pathname === registry + '/' + channel.id) return route.fulfill({ json: channel })
    if (pathname === registry + '/foreign-account') return route.fulfill({ status: 404, json: { code: 'VALIDATION_CHANNEL_NOT_FOUND' } })
    if (pathname === registry + '/foreign-response') return route.fulfill({ json: { ...channel, id: 'foreign-response',
      user_id: 'owner-b', title: 'Foreign channel on the same asset' } })
    if (pathname === registry + '/wrong-record') return route.fulfill({ json: channel })
    return route.fulfill({ json: { items: [] } })
  })
  return { state, channel, path, registry, requests }
}

for (const locale of ['en', 'ru']) test(`Meta in-channel ${locale} uses its exact record and preserves Add channel and regional policy`, async ({ page }, testInfo) => {
  const ru = locale === 'ru'
  const platform = ru ? 'instagram' : 'facebook'
  const theme = ru ? 'dark' : 'light'
  const disabled = metaTestDisabled.has(platform)
  const { state, channel, path, registry, requests } = await mockMetaChannelPage(page, { locale, theme }, platform)
  const editPath = `${path}/${channel.id}/edit`
  const addLabel = ru ? 'Добавить канал' : 'Add channel'
  const platformLabel = ru ? 'Платформа' : 'Platform'
  const oauthLabel = ru ? 'Подключить Meta' : 'Connect Meta'
  await page.goto(path)
  await expect(page.locator('.channels-registry-list').getByText(channel.title)).toBeVisible()
  await expect(page.locator('a[href="/settings/meta-connections"]')).toHaveCount(0)
  await page.locator('.toolbar-actions').getByRole('link', { name: addLabel, exact: true }).click()
  await expect(page).toHaveURL(path + '/add')
  const platforms = page.getByRole('combobox', { name: platformLabel, exact: true })
  await expect(platforms).toHaveValue('telegram')
  if (disabled) await expect(platforms.locator(`option[value="${platform}"]`)).toHaveCount(0)
  else {
    await platforms.selectOption(platform)
    await expect(page.getByRole('button', { name: oauthLabel, exact: true })).toBeVisible()
  }
  await page.goBack()
  await page.locator(`a[href="${editPath}"]`).click()
  await expect(page).toHaveURL(editPath)
  const panel = page.getByRole('region', { name: ru ? 'Подключение Meta' : 'Meta connection' })
  await expect(panel).toBeVisible()
  await page.getByRole('button', { name: ru ? 'Скрыть помощника' : 'Hide assistant', exact: true }).click()
  await expect(panel.getByText(channel.platform_channel_id, { exact: true })).toBeVisible()
  await expect(panel.getByText(ru ? 'Сохранена' : 'Saved', { exact: true })).toBeVisible()
  await expect(panel).not.toContainText(/fixture-private|owner-a/)
  await expect(page.getByText('fixture-private-credential', { exact: true })).toHaveCount(0)
  await expect(page.getByRole('button', { name: oauthLabel, exact: true })).toHaveCount(0)
  const save = page.getByRole('button', { name: ru ? 'Сохранить' : 'Save', exact: true })
  if (disabled) {
    await expect(page.getByRole('heading', { name: ru ? 'Сведения о канале' : 'Channel details', level: 1 })).toBeVisible()
    await expect(panel).toContainText(ru ? 'В этом регионе управление каналом недоступно.' : 'Channel management is unavailable in this region.')
    await expect(panel.getByRole('link')).toHaveCount(0)
    await expect(save).toHaveCount(0)
  } else {
    await expect(panel).toContainText(ru ? 'Доступ Meta для этого воркспейса не подтверждён.' : 'Meta access for this workspace could not be verified.')
    await expect(save).toBeVisible()
  }
  await page.screenshot({ path: testInfo.outputPath(`meta-channel-${locale}-${theme}-desktop.png`), fullPage: true })
  await page.setViewportSize({ width: ru ? 320 : 390, height: 900 })
  await expect(page.getByRole('button', { name: ru ? 'Открыть меню' : 'Open menu' })).toBeVisible()
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true)
  await page.screenshot({ path: testInfo.outputPath(`meta-channel-${locale}-${theme}-mobile.png`), fullPage: true })
  await page.getByRole('button', { name: ru ? 'Открыть меню' : 'Open menu' }).click()
  await expect(page.locator('a[href="/settings/meta-connections"]')).toHaveCount(0)
  await page.keyboard.press('Escape')
  if (disabled) {
    await page.goto(`${path}/add?platform=${platform}`)
    await expect(platforms).toHaveValue('telegram')
    await expect(page.getByRole('button', { name: oauthLabel, exact: true })).toHaveCount(0)
  } else {
    await panel.getByRole('link', { name: addLabel, exact: true }).click()
    await expect(page).toHaveURL(`${path}/add?platform=${platform}`)
    await expect(platforms).toHaveValue(platform)
    await expect(page.getByRole('button', { name: oauthLabel, exact: true })).toBeVisible()
    await page.goBack()
    await page.locator('#edit-title').fill('Updated channel')
    await save.click()
    await expect(page).toHaveURL(path + '?success=channel_updated')
  }
  expect(requests.filter(request => request.method === 'PATCH')).toEqual(disabled ? [] : [{ path: registry + '/' + channel.id, method: 'PATCH' }])
  expect(state.calls.filter(call => call.path.includes('meta-connections') || call.path.includes('/credentials/meta'))).toEqual([])
  expect(state.errors).toEqual([])
})

test('Meta in-channel refuses missing, foreign-owner and wrong-record responses', async ({ page }) => {
  const { state, path, requests } = await mockMetaChannelPage(page, { locale: 'en' }, 'instagram')
  for (const id of ['foreign-account', 'foreign-response', 'wrong-record']) {
    await page.goto(`${path}/${id}/edit`)
    await expect(page.getByText('Channel not found', { exact: true })).toBeVisible()
    await expect(page.getByRole('region', { name: 'Meta connection' })).toHaveCount(0)
    await expect(page.getByText('Foreign channel on the same asset')).toHaveCount(0)
    await expect(page.getByRole('button', { name: 'Save', exact: true })).toHaveCount(0)
  }
  expect(requests.filter(request => request.method !== 'GET')).toEqual([])
  expect(state.calls.filter(call => call.path.includes('meta-connections') || call.path.includes('/credentials/meta'))).toEqual([])
})

test('Meta owner inventory ignores workspace selectors and never becomes a publication recipient', async ({ page }) => {
  const state = await mockMetaOwner(page)
  state.users['owner-a'] = { ...metaOwner('owner-a'), workspaces: saasUser.workspaces }
  await page.goto('/settings/meta-connections?workspace=foreign&owner_id=foreign&workspace_id=foreign')
  await expect(metaCards(page)).toHaveCount(1)
  await expect(page.locator('.workspace-switcher')).toHaveCount(0)
  await expect(page.getByRole('button', { name: /^(publish|connect|reconnect|delete|move|claim)(?:\s|$)/i })).toHaveCount(0)
  await expect(page.locator('a[href*="oauth"], a[href*="authorize"]')).toHaveCount(0)
  await expect(metaCards(page).locator('input, select')).toHaveCount(0)
  await expect(metaCards(page)).not.toContainText('foreign')
  for (const path of ['/SETTINGS/META-CONNECTIONS/?workspace=foreign', '/settings/meta-%63onnections/?workspace=foreign']) {
    await page.goto(path)
    await expect(metaCards(page)).toHaveCount(1)
    await expect(page.locator('.workspace-switcher')).toHaveCount(0)
  }
  expect(state.calls.every(call => call.path === '/me/meta-connections' && call.method === 'GET' && JSON.stringify(call.query) === JSON.stringify([['limit', '50']]))).toBe(true)
  // Existing workspace adapter stays separate, with no inventory request or merge.
  state.calls.length = 0
  await page.route('**/workspaces/ws-1/channel-registry', route => route.fulfill({ contentType: 'application/json', body: JSON.stringify({ items: [], total: 0, limit: 20, offset: 0 }) }))
  expect(await page.evaluate(async () => (await import('/src/adapters/channels.js')).listChannelRegistry('ws-1'))).toEqual({ items: [], total: 0, limit: 20, offset: 0 })
  expect(state.calls).toEqual([])
  expect(await page.evaluate(() => Object.entries(localStorage).some(([key, value]) => !['postbridge_token', 'postbridge.locale', 'postbridge.theme'].includes(key) && /native-a|00012345678901234567890/.test(value)))).toBe(false)
})

test('Meta owner inventory keeps IDs on refresh, paginates and recovers after a failed next page', async ({ page }) => {
  const state = await mockMetaOwner(page)
  const cursor = 'opaque/owner+a&b='
  state.result = metaInventory([metaRow('native-a')], cursor)
  await page.goto('/settings/meta-connections')
  await expect(metaCards(page)).toHaveCount(1)
  state.inventory = ({ json }) => json({ message: 'private backend detail' }, 503)
  await page.getByRole('button', { name: 'Show more', exact: true }).click()
  await expect(page.getByRole('alert')).toContainText('Connections could not be loaded')
  await expect(metaCards(page)).toHaveCount(1)
  state.inventory = ({ url, json }) => json(url.searchParams.get('cursor') === cursor ? metaInventory([metaRow('native-b')], 'page-3') : metaInventory([metaRow('native-a', { state: 'saved' })]))
  await page.getByRole('button', { name: 'Show more', exact: true }).click()
  await expect(metaCards(page)).toHaveCount(2)
  expect(state.calls.at(-1).query).toEqual([['limit', '50'], ['cursor', cursor]])
  state.inventory = ({ json }) => json(metaInventory([metaRow('wrong-cycle')], 'page-3'))
  await page.getByRole('button', { name: 'Show more', exact: true }).click()
  await expect(page.getByRole('alert')).toBeVisible()
  await expect(metaCards(page)).toHaveCount(2)
  await expect(page.locator('[data-meta-connection-id="wrong-cycle"]')).toHaveCount(0)
  state.inventory = ({ json }) => json(metaInventory([metaRow('native-a', { state: 'saved' }), metaRow('native-b', { state: 'reconnect_required' })]))
  await page.getByRole('button', { name: 'Refresh', exact: true }).click()
  await expect(metaCards(page).locator('strong')).toHaveText(['Saved', 'Access confirmation needed'])
  expect(await metaCards(page).evaluateAll(rows => rows.map(row => row.dataset.metaConnectionId))).toEqual(['native-a', 'native-b'])
  await expect(page.getByRole('button', { name: 'Show more', exact: true })).toHaveCount(0)
  expect(state.calls.every(call => call.method === 'GET')).toBe(true)
})

const invalidMetaReplies = [
  ['404', 404, { message: 'foreign-secret-detail' }],
  ['503', 503, { message: 'foreign-secret-detail' }],
  ['HTML', 200, '<html>foreign-secret-detail</html>'],
  ['old envelope', 200, { items: [] }],
  ['new version', 200, { ...metaInventory(), schema_version: 2 }],
  ['wrong scope', 200, { ...metaInventory(), scope: 'workspace_inventory' }],
  ['owner field', 200, metaInventory([{ ...metaRow('foreign'), owner_id: 'foreign-secret-detail' }])],
  ['workspace field', 200, metaInventory([{ ...metaRow('foreign'), workspace_id: 'foreign-secret-detail' }])],
  ['credential field', 200, metaInventory([{ ...metaRow('foreign'), credentials_ref: 'foreign-secret-detail' }])],
  ['usable true', 200, metaInventory([metaRow('foreign', { usable: true })])],
]

for (const [label, status, body] of invalidMetaReplies.slice(0, 4)) {
  test(`Meta owner inventory first ${label} response is not an empty successful list`, async ({ page }) => {
    const state = await mockMetaOwner(page)
    state.inventory = ({ route }) => route.fulfill({ status, contentType: typeof body === 'string' ? 'text/html' : 'application/json', body: typeof body === 'string' ? body : JSON.stringify(body) })
    await page.goto('/settings/meta-connections')
    await expect(page.getByRole('alert')).toBeVisible()
    await expect(page.getByText('Your account has no saved Meta connections.', { exact: true })).toHaveCount(0)
    await expect(metaCards(page)).toHaveCount(0)
    await expect(page.locator('body')).not.toContainText('foreign-secret-detail')
    state.inventory = null
    state.result = metaInventory()
    await page.getByRole('button', { name: 'Refresh', exact: true }).click()
    await expect(page.getByText('Your account has no saved Meta connections.', { exact: true })).toBeVisible()
    await expect(page.getByRole('alert')).toHaveCount(0)
  })
}

test('Meta owner inventory failures and foreign fields preserve only confirmed same-session rows', async ({ page }) => {
  const state = await mockMetaOwner(page)
  await page.goto('/settings/meta-connections')
  await expect(metaCards(page)).toHaveCount(1)
  for (const [, status, body] of invalidMetaReplies) {
    state.inventory = ({ route }) => route.fulfill({ status, contentType: typeof body === 'string' ? 'text/html' : 'application/json', body: typeof body === 'string' ? body : JSON.stringify(body) })
    await page.getByRole('button', { name: 'Refresh', exact: true }).click()
    await expect(page.getByRole('alert')).toContainText('Showing the last confirmed data from this session.')
    await expect(metaCards(page)).toHaveCount(1)
    await expect(metaCards(page)).toHaveAttribute('data-meta-connection-id', 'native-a')
    await expect(page.locator('body')).not.toContainText('foreign-secret-detail')
    await expect(page.getByText('Your account has no saved Meta connections.', { exact: true })).toHaveCount(0)
  }
  state.inventory = null
  state.result = metaInventory([metaRow('native-a', { state: 'saved' })])
  await page.getByRole('button', { name: 'Refresh', exact: true }).click()
  await expect(metaCards(page).locator('strong')).toHaveText('Saved')
  await expect(page.getByRole('alert')).toHaveCount(0)
})

for (const lateStatus of [200, 401]) {
  test(`Meta owner inventory actor switch ignores a late ${lateStatus} result even without transport cancellation`, async ({ page }) => {
    const state = await mockMetaOwner(page, { ignoreAbort: true })
    await page.goto('/settings/meta-connections')
    await expect(metaCards(page)).toHaveCount(1)
    const old = deferredMeta(), nextUser = deferredMeta()
    state.inventory = async ({ actor, json }) => {
      if (actor === 'owner-a') { await old.promise; return json(metaInventory([metaRow('late-foreign-a')]), lateStatus) }
      return json(metaInventory([metaRow('native-b')]))
    }
    state.me = async ({ actor, json }) => { if (actor === 'owner-b') await nextUser.promise; return json(state.users[actor]) }
    const beforeRefresh = state.calls.filter(call => call.actor === 'owner-a').length
    await page.getByRole('button', { name: 'Refresh', exact: true }).click()
    await expect.poll(() => state.calls.filter(call => call.actor === 'owner-a').length).toBeGreaterThan(beforeRefresh)
    await page.evaluate(async () => { (await import('/src/adapters/sessionToken.js')).setToken('owner-b') })
    await expect(metaCards(page)).toHaveCount(0)
    nextUser.resolve()
    await expect(metaCards(page)).toHaveAttribute('data-meta-connection-id', 'native-b')
    await page.evaluate(() => {
      window.__metaObserved = []
      new MutationObserver(() => window.__metaObserved.push(...[...document.querySelectorAll('[data-meta-connection-id]')].map(e => e.dataset.metaConnectionId))).observe(document.body, { subtree: true, childList: true })
    })
    const response = page.waitForResponse(response => response.url().includes('/me/meta-connections') && response.status() === lateStatus && response.request().headers().authorization === 'Bearer owner-a')
    old.resolve()
    await (await response).finished()
    await page.evaluate(() => new Promise(done => requestAnimationFrame(() => requestAnimationFrame(done))))
    // The response is consumed asynchronously; a same-session refresh is a bounded
    // completion barrier and must still retain actor B's record and token.
    await page.getByRole('button', { name: 'Refresh', exact: true }).click()
    await expect(metaCards(page)).toHaveAttribute('data-meta-connection-id', 'native-b')
    expect(await page.evaluate(() => ({ token: localStorage.getItem('postbridge_token'), observed: window.__metaObserved }))).toEqual({ token: 'owner-b', observed: expect.not.arrayContaining(['late-foreign-a', 'native-a']) })
    await page.getByRole('button', { name: 'Log out', exact: true }).click()
    await expect(page).toHaveURL(/\/login$/)
    await expect(metaCards(page)).toHaveCount(0)
    expect(await page.evaluate(() => localStorage.getItem('postbridge_token'))).toBeNull()
    expect(state.errors).toEqual([])
  })
}

test('Meta owner inventory a new token for the same actor starts without old confirmed rows', async ({ page }) => {
  const state = await mockMetaOwner(page)
  state.users['owner-a-new-token'] = metaOwner('owner-a')
  await page.goto('/settings/meta-connections')
  await expect(metaCards(page)).toHaveCount(1)
  state.inventory = ({ json }) => json({ code: 'NOT_READY' }, 503)
  await page.evaluate(async () => { (await import('/src/adapters/sessionToken.js')).setToken('owner-a-new-token') })
  await expect(page.getByRole('alert')).toBeVisible()
  await expect(metaCards(page)).toHaveCount(0)
  await expect(page.getByRole('alert')).not.toContainText('Showing the last confirmed')
})

for (const status of [401, 403]) {
  test(`Meta owner inventory clears confirmed rows on ${status}`, async ({ page }) => {
    const state = await mockMetaOwner(page)
    await page.goto('/settings/meta-connections')
    await expect(metaCards(page)).toHaveCount(1)
    state.inventory = ({ json }) => json({ message: 'foreign-secret-detail' }, status)
    await page.getByRole('button', { name: 'Refresh', exact: true }).click()
    await expect(metaCards(page)).toHaveCount(0)
    if (status === 401) {
      await expect(page).toHaveURL(/\/login$/)
      expect(await page.evaluate(() => localStorage.getItem('postbridge_token'))).toBeNull()
    } else {
      await expect(page.getByRole('alert')).toContainText('Access to connections is unavailable')
      expect(await page.evaluate(() => localStorage.getItem('postbridge_token'))).toBe('owner-a')
    }
    await expect(page.locator('body')).not.toContainText('foreign-secret-detail')
  })
}

test('Meta owner inventory adapter enforces the frozen schema and selfhost performs no owner request', async ({ page }) => {
  const state = await mockMetaOwner(page)
  await page.goto('/settings/meta-connections')
  await expect(metaCards(page)).toHaveCount(1)
  const checks = await page.evaluate(async ({ valid }) => {
    const { parseMetaOwnerInventory, listMyMetaConnections } = await import('/src/adapters/channels.js')
    const rejected = value => { try { parseMetaOwnerInventory(value); return false } catch { return true } }
    const row = valid.items[0]
    const invalid = [null, [], {}, { ...valid, next_cursor: 1 }, { ...valid, next_cursor: 'x'.repeat(1025) }, { ...valid, extra: 'foreign' },
      ...[{ id: '' }, { id: 42 }, { id: 'x'.repeat(65) }, { platform: 'vk' }, { title: {} }, { title: 'x'.repeat(256) }, { platform_channel_id: 1234 }, { platform_channel_id: 'x'.repeat(256) }, { usable: true }, { usable: 0 }, { state: 'ready' }].map(change => ({ ...valid, items: [{ ...row, ...change }] })),
      { ...valid, items: Array.from({ length: 101 }, (_, i) => ({ ...row, id: `id-${i}` })) }, { ...valid, items: [row, row] }]
    const results = invalid.map(rejected)
    const unicode = parseMetaOwnerInventory({ ...valid, items: [{ ...row, title: '😀'.repeat(255) }] }).items[0].title
    const previous = location.href
    history.replaceState(null, '', '/web/settings/meta-connections')
    let selfhostGuard = false
    try { await listMyMetaConnections() } catch { selfhostGuard = true }
    history.replaceState(null, '', previous)
    return { results, unicode, selfhostGuard }
  }, { valid: state.result })
  expect(checks.results.every(Boolean)).toBe(true)
  expect(checks.unicode).toBe('😀'.repeat(255))
  expect(checks.selfhostGuard).toBe(true)
  expect(state.calls.every(call => call.path === '/me/meta-connections' && !call.query?.some(([name]) => name === 'workspace' || name === 'owner_id'))).toBe(true)
})

test('video edit preview in the English assistant applies only by confirmation and opens the returned version', async ({ page }, testInfo) => {
  await mockSaasBff(page)
  const { project_id: project, version } = videoEdit.chat_response.video_selection
  const path = `/workspaces/ws-1/content/videos/${project}`
  const cardPath = '/workspaces/ws-1/assistant/actions/321'
  let applyCount = 0
  let request
  const revisions = [2, 3, 4].map(version => ({ version, id: `revision-${version}`, mode: 'manual', status: 'succeeded',
    scenes: [{ asset_id: '22000000-0000-4000-8000-000000000002', duration_seconds: 4, kind: 'image' }] }))
  await page.route('**/workspaces/ws-1/videos**', route => {
    const endpoint = new URL(route.request().url()).pathname
    if (endpoint.endsWith('/capabilities')) return route.fulfill({ json: { enabled: true, autopilot_enabled: true } })
    if (endpoint.endsWith('/batches')) return route.fulfill({ json: { items: [] } })
    expect(endpoint).toBe(`/workspaces/ws-1/videos/${project}`)
    const available = applyCount ? revisions : revisions.slice(0, 2)
    return route.fulfill({ json: { id: project, brief: 'Product demonstration',
      current: available.at(-1), current_version: available.at(-1).version, revisions: available } })
  })
  await page.route('**/workspaces/ws-1/assistant/help', route => {
    request = route.request().postDataJSON()
    return route.fulfill({ json: videoEdit.chat_response })
  })
  let respond
  const pending = new Promise(resolve => { respond = resolve })
  await page.route(`**${cardPath}/apply`, async route => {
    expect(route.request().method()).toBe('POST')
    applyCount++
    await pending
    return route.fulfill({ json: videoEdit.apply_response })
  })
  await page.route(`**${cardPath}`, route => route.fulfill({ json: {
    ...videoEdit.chat_response, ...videoEdit.apply_replay_response,
    video_action: { ...videoEdit.chat_response.video_action, status: 'applied' },
  } }))
  await page.addInitScript(() => {
    localStorage.setItem('postbridge_token', 'saas-token')
    localStorage.setItem('postbridge.locale', 'en')
  })
  await page.setViewportSize({ width: 390, height: 844 })
  await page.goto(`${path}?version=${version}`)
  await expect(page.getByRole('combobox', { name: 'Language and version' })).toHaveValue('3')
  await page.getByLabel('What would you like to change?').fill('Extend scene two by one second and use sepia')
  await page.getByRole('button', { name: 'Edit with the assistant', exact: true }).click()
  const card = page.getByRole('region', { name: 'Video edit preview' })
  await expect(card).toContainText('Демонстрация товара')
  await expect(card.getByRole('link', { name: 'Selected version 3' })).toHaveAttribute('href', `${path}?version=3`)
  await expect(card).toContainText('Video duration 12 → 13 s')
  await expect(card.getByText('Scene 2', { exact: true })).toBeVisible()
  await expect(card.getByText('4 s', { exact: true })).toBeVisible()
  await expect(card.getByText('5 s', { exact: true })).toBeVisible()
  await expect(card.getByText('22000000-0000-4000-8000-000000000002', { exact: true })).toHaveCount(2)
  await expect(card.getByText('Это второй кадр.', { exact: true })).toHaveCount(2)
  await expect(card.getByText('No effect', { exact: true })).toBeVisible()
  await expect(card.getByText('Sepia', { exact: true })).toBeVisible()
  expect(request.client_context.video_project_id).toBe(project)
  expect(request.client_context.video_selected_version).toBe(3)
  expect(applyCount).toBe(0)
  expect(await card.evaluate(node => node.scrollWidth <= node.clientWidth)).toBe(true)
  await page.screenshot({ path: testInfo.outputPath('assistant-video-edit-preview-mobile.png') })
  await card.getByRole('button', { name: 'Apply edits' }).evaluate(button => { button.click(); button.click() })
  await expect.poll(() => applyCount).toBe(1)
  await expect(card.getByRole('status')).toContainText('Applying edits')
  respond()
  await expect(card.getByRole('link', { name: 'Open version 4' })).toHaveAttribute('href', `${path}?version=4`)
  await expect(page).toHaveURL(`${path}?version=3`)
  await expect(page.getByRole('combobox', { name: 'Language and version' })).toHaveValue('3')
  await expect(card.getByRole('button', { name: 'Apply edits' })).toHaveCount(0)
  await card.getByRole('link', { name: 'Open version 4' }).click()
  await expect(page.getByRole('combobox', { name: 'Language and version' })).toHaveValue('4')
  await page.goto(`${path}?assistant_card=321`)
  await expect(card.getByRole('link', { name: 'Open version 4' })).toHaveAttribute('href', `${path}?version=4`)
  await expect(card.getByRole('button', { name: 'Apply edits' })).toHaveCount(0)
  expect(applyCount).toBe(1)
})

async function mockReadyReleaseSchedule(page, { locale, kind, initial }) {
  await mockSaasBff(page)
  const taskId = '51000000-0000-4000-8000-000000000001'
  const sourceId = '51000000-0000-4000-8000-000000000002'
  const task = { id: taskId, channel_id: 'channel-postbridge', mode: kind === 'video' ? 'video_autopilot' : 'topic_scout',
    status: 'active', goal_text: 'Harbor archive issues', schedule_cron: '0 9 * * *', timezone: 'UTC', created_by: saasUser.id,
    task_config: kind === 'video' ? { material_source_task_id: sourceId, auto_publication: {}, production_lead_minutes: 30 }
      : { editorial_media: {} } }
  const source = { id: sourceId, channel_id: task.channel_id, mode: 'topic_scout', status: 'active',
    goal_text: 'Archive materials', task_config: { materials: { source: {
      providers: ['wikimedia_commons'], queries: ['harbor'], min_frames: 1,
    } } } }
  const base = '/workspaces/ws-1'
  const writes = []
  let state = initial
  await page.route(`**${base}/videos/schedules`, route => route.fulfill({ json: { items: [task] } }))
  await page.route(`**${base}/agent/tasks`, route => route.fulfill({ json: { items: [task, source] } }))
  await page.route(`**${base}/agent/runs`, route => route.fulfill({ json: { items: [] } }))
  await page.route(`**${base}/agent/review-queue`, route => route.fulfill({ json: { items: [] } }))
  await page.route(`**${base}/agent/tasks/${taskId}/ready-buffer`, route => {
    const request = route.request()
    if (request.method() === 'GET') return route.fulfill({ json: state })
    expect(request.method()).toBe('PUT')
    const { enabled, ...settings } = request.postDataJSON()
    writes.push({ enabled, ...settings })
    state = enabled ? { enabled, settings, horizon: settings.horizon, materials_ready: 0, preparing: 0, issues_ready: 0 }
      : { enabled }
    return route.fulfill({ json: state })
  })
  await page.addInitScript(locale => {
    localStorage.setItem('postbridge_token', 'synthetic-schedule-auth')
    localStorage.setItem('postbridge.locale', locale)
    localStorage.setItem('postbridge_support_assistant_hidden_ws-1', '1')
  }, locale)
  await page.goto(`${base}/agents/${kind === 'video' ? 'videos' : 'topic-scout'}?task=${taskId}`)
  return { writes, sourceId, update: value => { state = value } }
}

const releaseBufferStatus = {
  enabled: true, horizon: 2, materials_ready: 2, preparing: 1, issues_ready: 0,
  settings: { horizon: 2, max_attempts: 2, sources: [{ source_id: 'wikimedia_commons', query: 'harbor' }] },
}

const releaseOutcome = {
  outcome_id: '51000000-0000-4000-8000-000000000003',
  slot_at: '2026-12-05T05:30:00Z', deadline_at: '2026-12-05T06:00:00Z',
  channels: [
    { id: '51000000-0000-4000-8000-000000000004', title: 'Harbor community', platform: 'telegram' },
    { id: '51000000-0000-4000-8000-000000000005', title: 'Harbor news', platform: 'max' },
  ],
}

test('ready buffer shows current recovery alongside the previous release without confusing delivery with email', async ({ page }, testInfo) => {
  const recovery = { release_id: '51000000-0000-4000-8000-000000000006', state: 'recovering', stage: 'production',
    reason: 'VIDEO_RENDER_FAILED', action: 'retry_saved_assembly' }
  const outcome = { ...releaseOutcome, state: 'missed', stage: 'budget', reason: 'VIDEO_SCHEDULE_MONTHLY_BUDGET',
    action: 'kept_draft', notice_state: 'queued' }
  const { update, writes } = await mockReadyReleaseSchedule(page, { locale: 'en', kind: 'video',
    initial: { ...releaseBufferStatus, current_recovery: recovery, last_outcome: outcome } })
  const buffer = page.getByRole('region', { name: 'Ready release buffer' })
  const current = buffer.getByRole('region', { name: 'Current recovery' })
  const latest = buffer.getByRole('region', { name: 'Latest scheduled release' })
  await expect(current).toContainText('Production')
  await expect(current).toContainText('The previous assembly attempt did not finish.')
  await expect(current).toContainText('Retrying assembly from saved materials.')
  await expect(current).not.toContainText('Harbor community')
  await expect(latest).toContainText('Scheduled release missed')
  await expect(latest).toContainText('Budget check')
  await expect(latest).toContainText('This schedule reached its monthly budget.')
  await expect(latest).toContainText('The draft was kept.')
  await expect(latest.getByRole('listitem')).toHaveText(['Harbor community · Telegram', 'Harbor news · MAX'])
  await expect(latest.locator('time')).toHaveCount(2)
  await expect(latest).toContainText('Email notification queued for sending.')
  await expect(buffer.getByText('Delivery confirmed', { exact: true })).toHaveCount(0)
  await buffer.screenshot({ path: testInfo.outputPath('recovery-and-previous-release.png') })

  update({ ...releaseBufferStatus, last_outcome: { ...outcome, notice_state: null } })
  await buffer.getByRole('button', { name: 'Refresh' }).click()
  await expect(latest).toContainText('Scheduled release missed')
  await expect(latest.getByText(/Email notification/)).toHaveCount(0)

  update({ ...releaseBufferStatus, last_outcome: { ...outcome, state: 'verification_required', stage: 'delivery',
    reason: 'READY_BUFFER_DELIVERY_UNCONFIRMED', action: 'verify_existing_delivery', notice_state: 'pending' } })
  await buffer.getByRole('button', { name: 'Refresh' }).click()
  await expect(latest).toContainText('Delivery needs verification')
  await expect(latest).toContainText('Check the outcome of the existing delivery.')
  await expect(latest).toContainText('Email notification is awaiting acceptance into the queue.')
  await expect(latest).not.toContainText('Scheduled release missed')
  await expect(latest).not.toContainText('Delivery confirmed')
  await expect(current).toHaveCount(0)

  update({ ...releaseBufferStatus, last_outcome: { ...outcome, state: 'recovering', stage: 'delivery',
    reason: 'READY_BUFFER_DELIVERY_PENDING', action: 'retry_original_target', notice_state: null } })
  await buffer.getByRole('button', { name: 'Refresh' }).click()
  await expect(latest.getByText('Recovering', { exact: true })).toBeVisible()
  await expect(latest).toContainText('Retrying delivery to the original channel.')
  await expect(latest.getByText(/Email notification/)).toHaveCount(0)

  update({ ...releaseBufferStatus, last_outcome: { ...outcome, state: 'waiting', stage: 'approval',
    reason: 'READY_BUFFER_ADMISSION_PENDING', action: 'waiting_for_slot', notice_state: null } })
  await buffer.getByRole('button', { name: 'Refresh' }).click()
  await expect(latest.getByText('Waiting', { exact: true })).toBeVisible()

  update({ ...releaseBufferStatus, last_outcome: { ...outcome, state: 'delivered', stage: 'delivery',
    reason: 'READY_BUFFER_DELIVERED', action: 'published_in_slot', notice_state: null } })
  await buffer.getByRole('button', { name: 'Refresh' }).click()
  await expect(latest).toContainText('Delivery confirmed')
  await expect(latest).toContainText('The release was published before the deadline.')
  await expect(latest.getByText(/Email notification/)).toHaveCount(0)
  expect(writes).toEqual([])
})

test('ready buffer renders Russian outcome details and keeps legacy editorial settings usable', async ({ page }, testInfo) => {
  await page.setViewportSize({ width: 390, height: 844 })
  const { update, writes, sourceId } = await mockReadyReleaseSchedule(page, {
    locale: 'ru', kind: 'editorial', initial: { enabled: false },
  })
  const buffer = page.getByRole('region', { name: 'Запас готовых выпусков' })
  const current = buffer.getByRole('region', { name: 'Текущее восстановление' })
  const latest = buffer.getByRole('region', { name: 'Последний выпуск' })
  await expect(buffer).toContainText('Запас выключен.')
  await expect(current).toHaveCount(0)
  await expect(latest).toHaveCount(0)

  await buffer.getByRole('button', { name: 'Настроить запас' }).click()
  await expect(buffer.getByRole('combobox', { name: 'Расписание подбора материалов' })).toHaveValue(sourceId)
  await buffer.getByRole('spinbutton', { name: 'Плановый запас (выпуски)' }).fill('3')
  await buffer.getByRole('checkbox', { name: 'Генерировать изображение для выпуска' }).check()
  await buffer.getByRole('button', { name: 'Включить запас' }).click()
  await expect(buffer.getByRole('button', { name: 'Изменить настройки запаса' })).toBeVisible()
  expect(writes[0]).toEqual({ enabled: true, horizon: 3, max_attempts: 2,
    material_source_task_id: sourceId, generate_image: true, editorial_language: 'en',
    sources: [{ source_id: 'wikimedia_commons', query: 'harbor' }] })
  await expect(current).toHaveCount(0)
  await expect(latest).toHaveCount(0)

  update({ ...releaseBufferStatus, last_outcome: { ...releaseOutcome, state: 'missed', stage: 'format',
    reason: 'READY_BUFFER_INPUT_FORMAT_UNSUPPORTED', action: 'stopped_for_slot', notice_state: 'recipient_unavailable' } })
  await buffer.getByRole('button', { name: 'Обновить' }).click()
  await expect(latest).toContainText('Выпуск пропущен')
  await expect(latest).toContainText('Проверка формата')
  await expect(latest).toContainText('Формат материалов или выпуска не поддерживается.')
  await expect(latest).toContainText('Попытки для этого выпуска остановлены.')
  await expect(latest).toContainText('Нет получателя для уведомления по почте.')
  await expect(latest.getByRole('listitem').first()).toHaveText('Harbor community · Телеграм')
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true)
  await buffer.screenshot({ path: testInfo.outputPath('editorial-outcome-mobile.png') })

  await buffer.getByRole('button', { name: 'Выключить запас' }).click()
  await expect(buffer).toContainText('Запас выключен.')
  await expect(latest).toHaveCount(0)
  expect(writes[1]).toEqual({ enabled: false })
  expect(writes).toHaveLength(2)
})
