import { useEffect, useLayoutEffect, useRef, useState } from 'react'
import { useLocation } from 'react-router-dom'
import { listPublicCaseLandings } from '../caseLandings'
import { useAuth } from '../useAuth'
import { useI18n } from '../i18n'
import { loadPublicGa4Config } from '../ga4/config'
import { createPublicGa4 } from '../ga4/controller'

const staticPages = new Set(['/pricing', '/agents/help', '/integrations/yandex-market', '/news'])
const casePages = new Set(listPublicCaseLandings().map(({ slug }) => '/cases/' + slug))
const initialOAuthHash = /(?:^#|&)\b(?:token|access_token|id_token)=/.test(window.location.hash)

function pageFor(path, search, { article, loading, user }) {
  if (article) return '/news/article'
  if (path === '/' || (path === '/home' && window.location.origin === 'https://postbridge.io')) {
    const params = new URLSearchParams(search)
    if (loading || user || initialOAuthHash || (params.has('code') && params.has('state'))) return null
    return path
  }
  if (staticPages.has(path)) return path
  return casePages.has(path) ? '/cases/detail' : null
}

function Ga4Region({ config, page, pathname, search, settings, login }) {
  const { locale } = useI18n()
  const container = useRef(null)
  const tracker = useRef(null)

  useLayoutEffect(() => {
    const controller = createPublicGa4(container.current, config)
    tracker.current = controller
    return () => controller.dispose()
  }, [config])

  useLayoutEffect(() => {
    tracker.current.update({
      key: pathname,
      page,
      locale,
      settings,
      login,
    })
  }, [pathname, page, locale, search, settings, login, config])
  return <div id={page ? 'postbridge-ga4' : undefined} ref={container} />
}

function requestsSettings(search) {
  const params = new URLSearchParams(search)
  return params.get('ga4-settings') === '1' || params.get('cookie-settings') === '1'
}

export default function PublicGa4({ article = false }) {
  const { pathname, search } = useLocation()
  const { user, loading } = useAuth()
  const [config, setConfig] = useState(null)
  const [pendingSettings, setPendingSettings] = useState(pathname === '/' && requestsSettings(search))
  const page = pageFor(pathname, search, { article, loading, user })
  const login = pathname === '/login'
  const showSettings = Boolean(page || pathname === '/' || login) && requestsSettings(search)

  useEffect(() => {
    if (!page && !showSettings && !pendingSettings && !login) return undefined
    let current = true
    loadPublicGa4Config().then(value => {
      if (current) setConfig(value)
    })
    return () => { current = false }
  }, [page, showSettings, pendingSettings, login])

  useEffect(() => {
    if (config && pendingSettings) setPendingSettings(false)
  }, [config, pendingSettings])

  return config ? (
    <Ga4Region
      config={config}
      page={page}
      pathname={pathname}
      search={search}
      settings={showSettings || pendingSettings}
      login={login}
    />
  ) : null
}
