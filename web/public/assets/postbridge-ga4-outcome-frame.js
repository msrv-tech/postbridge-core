(() => {
  const channel = 'postbridge-ga4-outcome-v1'
  const parentOrigins = {
    'https://www.postbridge.ru': 'https://postbridge.ru',
    'https://www.postbridge.io': 'https://postbridge.io',
  }
  const parentOrigin = parentOrigins[location.origin]
  if (!parentOrigin || window.parent === window) return
  const sent = new Set()
  let configuredId

  const publicPaths = new Map([
    ['/', 'Postbridge'], ['/news', 'News'], ['/news/article', 'News article'],
    ['/pricing', 'Pricing'], ['/cases/detail', 'Use case'], ['/agents/help', 'Agent FAQ'],
    ['/integrations/yandex-market', 'Yandex Market integration'],
  ])
  if (parentOrigin === 'https://postbridge.io') publicPaths.set('/home', 'Postbridge')
  const referrers = new Set([
    '', 'https://www.google.com/', 'https://www.google.ru/', 'https://yandex.ru/',
    'https://ya.ru/', 'https://www.bing.com/', 'https://duckduckgo.com/',
  ])
  const neutral = { page_location: parentOrigin + '/', page_title: 'Postbridge', page_referrer: '' }

  function publicFields(view) {
    if (typeof view?.location !== 'string' || typeof view?.title !== 'string') return null
    if (!view.location.startsWith(parentOrigin)) return null
    const title = publicPaths.get(view.location.slice(parentOrigin.length))
    if (title !== view.title || !referrers.has(view.referer)) return null
    const fields = { page_location: view.location, page_title: title, page_referrer: view.referer }
    for (const key of ['campaign_source', 'campaign_medium', 'campaign_name']) {
      const value = view.attribution?.[key]
      if (typeof value === 'string') fields[key] = value
    }
    return fields
  }

  function configure(id, fields) {
    configuredId = id
    window.dataLayer = []
    window.gtag = function gtag() { window.dataLayer.push(arguments) }
    window.gtag('consent', 'default', {
      analytics_storage: 'granted',
      ad_storage: 'denied',
      ad_user_data: 'denied',
      ad_personalization: 'denied',
    })
    window.gtag('set', { send_page_view: false, ...fields })
    window.gtag('js', new Date())
    window.gtag('config', id, {
      send_page_view: false,
      allow_google_signals: false,
      allow_ad_personalization_signals: false,
      ...fields,
    })
    const script = document.createElement('script')
    script.async = true
    script.referrerPolicy = 'no-referrer'
    script.src = 'https://www.googletagmanager.com/gtag/js?id=' + encodeURIComponent(id)
    document.head.append(script)
  }

  let kind
  window.addEventListener('message', message => {
    if (message.source !== window.parent || message.origin !== parentOrigin) return
    const data = message.data
    if (data?.channel !== channel || !['outcome', 'public-view'].includes(data.kind)) return
    const id = data.measurementId
    if (typeof id !== 'string' || !/^G-[A-Z0-9]{6,20}$/.test(id)) return
    if (configuredId && (configuredId !== id || kind !== data.kind)) return

    let event = 'page_view'
    let fields
    if (data.kind === 'public-view') {
      fields = publicFields(data.view)
      if (!fields) return
    } else {
      event = data.event
      if (!['sign_up', 'first_publication'].includes(event) || sent.has(event)) return
      sent.add(event)
      fields = neutral
    }
    kind = data.kind
    if (!configuredId) configure(id, fields)
    window.gtag('event', event, { send_to: id, ...fields })
  })
  window.parent.postMessage(channel, parentOrigin)
})()
