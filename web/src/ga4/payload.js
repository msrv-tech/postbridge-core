const searchOrigins = {
  'google.com': 'https://www.google.com/',
  'www.google.com': 'https://www.google.com/',
  'www.google.ru': 'https://www.google.ru/',
  'yandex.ru': 'https://yandex.ru/',
  'www.yandex.ru': 'https://yandex.ru/',
  'ya.ru': 'https://ya.ru/',
  'www.bing.com': 'https://www.bing.com/',
  'duckduckgo.com': 'https://duckduckgo.com/',
}
const sources = new Set(['telegram', 'max', 'vk', 'facebook', 'instagram', 'linkedin', 'x', 'reddit', 'rss', 'postbridge'])
const media = new Set(['social', 'organic_social', 'organic_video', 'email', 'referral', 'rss'])

export const publicPageTitles = new Map([
  ['/', 'Postbridge'],
  ['/home', 'Postbridge'],
  ['/news', 'News'],
  ['/news/article', 'News article'],
  ['/pricing', 'Pricing'],
  ['/cases/detail', 'Use case'],
  ['/agents/help', 'Agent FAQ'],
  ['/integrations/yandex-market', 'Yandex Market integration'],
])

export function publicPageView(path, entryUrl, referrer, campaigns) {
  const title = publicPageTitles.get(path)
  if (!title) return null
  const url = new URL(entryUrl)
  if (path === '/home' && url.origin !== 'https://postbridge.io') return null
  let referer = ''
  try {
    const previous = new URL(referrer)
    if (previous.protocol === 'https:' && Object.hasOwn(searchOrigins, previous.hostname)) {
      referer = searchOrigins[previous.hostname]
    }
  } catch {
    // Direct visits and unrecognized referrers carry no referrer value.
  }

  const attribution = {}
  for (const [parameter, key, values] of [
    ['utm_source', 'campaign_source', sources],
    ['utm_medium', 'campaign_medium', media],
    ['utm_campaign', 'campaign_name', campaigns],
  ]) {
    const [value, duplicate] = url.searchParams.getAll(parameter)
    if (duplicate === undefined && values.has(value)) attribution[key] = value
  }
  return { location: url.origin + path, title, referer, attribution }
}
