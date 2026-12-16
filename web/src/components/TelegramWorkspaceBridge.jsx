import { useEffect, useState } from 'react'
import { api } from '../adapters/apiClient'
import { useI18n } from '../i18n'

const errorKeys = {
  TELEGRAM_SETUP_NOT_VERIFIED: 'workspaceSession.telegramProofRequired',
  TELEGRAM_SETUP_BUSY: 'workspaceSession.telegramBusy',
  TELEGRAM_SETUP_UNAVAILABLE: 'workspaceSession.telegramUnavailable',
  TELEGRAM_CHANNEL_ALREADY_CONNECTED: 'workspaceSession.telegramAlreadyConnected',
  VALIDATION_CHANNEL_ALREADY_OWNED: 'workspaceSession.telegramAlreadyConnected',
  VALIDATION_CHANNEL_ID_INVALID: 'workspaceSession.telegramAddress',
  VALIDATION_TELEGRAM_CHANNEL_LOOKUP: 'workspaceSession.telegramAddress',
  VALIDATION_CHANNEL_ACCESS: 'workspaceSession.telegramPermissions',
}
const CHANNEL_DRAFT_KEY = 'postbridge_telegram_channel_draft'

function errorText(error, t) {
  const code = Object.keys(errorKeys).find((key) => error.code === key || error.code?.endsWith(`_${key}`))
  return code ? t(errorKeys[code]) : error.message
}

function safeSetup(result) {
  if (!result.ticket) return result
  const url = new URL(result.url)
  if (url.origin !== 'https://t.me' || !/^\/[A-Za-z0-9_]{5,32}$/.test(url.pathname)) {
    throw new Error('Telegram setup returned an invalid bot link')
  }
  return { ...result, url: url.href }
}

export default function TelegramWorkspaceBridge({ endpoint, onConnected }) {
  const { t } = useI18n()
  const [setup, setSetup] = useState(null)
  const [channel, setChannel] = useState('')
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const [statusUnavailable, setStatusUnavailable] = useState(false)
  const awaitingBot = setup?.state === 'awaiting_bot'
  const verified = setup?.state === 'verified'
  const ticket = setup?.ticket

  useEffect(() => {
    let value = ''
    if (verified) {
      try {
        const draft = JSON.parse(sessionStorage.getItem(CHANNEL_DRAFT_KEY))
        if (draft?.ticket === ticket && typeof draft.value === 'string') value = draft.value
      } catch { /* The form also works without browser storage. */ }
    }
    setChannel(value)
  }, [ticket, verified])

  function chooseChannel(value) {
    setChannel(value)
    try { sessionStorage.setItem(CHANNEL_DRAFT_KEY, JSON.stringify({ ticket, value })) }
    catch { /* The selection can still be submitted from this page. */ }
  }

  useEffect(() => {
    if (busy) return undefined
    const controller = new AbortController()
    let timer
    let checking = false

    async function refresh() {
      clearTimeout(timer)
      if (checking) return
      checking = true
      try {
        const result = safeSetup(await api(`${endpoint}/status`, { cache: 'no-store', signal: controller.signal }))
        if (controller.signal.aborted) return
        setSetup(result)
        setStatusUnavailable(false)
        if (result.state === 'awaiting_bot') timer = setTimeout(refresh, 1800)
      } catch {
        if (controller.signal.aborted) return
        setStatusUnavailable(true)
        timer = setTimeout(refresh, 5000)
      } finally {
        checking = false
      }
    }

    function onReturn() {
      if (!document.hidden) refresh()
    }

    refresh()
    window.addEventListener('focus', onReturn)
    window.addEventListener('pageshow', onReturn)
    document.addEventListener('visibilitychange', onReturn)
    return () => {
      controller.abort()
      clearTimeout(timer)
      window.removeEventListener('focus', onReturn)
      window.removeEventListener('pageshow', onReturn)
      document.removeEventListener('visibilitychange', onReturn)
    }
  }, [endpoint, busy])

  async function begin() {
    setBusy(true)
    setError('')
    setSetup(null)
    try {
      setSetup(safeSetup(await api(`${endpoint}/start`, { method: 'POST' })))
    } catch (failure) {
      setError(errorText(failure, t))
    } finally {
      setBusy(false)
    }
  }

  async function connect(event) {
    event.preventDefault()
    if (busy || !verified || !channel.trim()) return
    setBusy(true)
    setError('')
    try {
      await api(`${endpoint}/connect`, {
        method: 'POST', body: JSON.stringify({ ticket, channel_id: channel.trim() }),
      })
      try { sessionStorage.removeItem(CHANNEL_DRAFT_KEY) } catch { /* Optional draft. */ }
      onConnected()
    } catch (failure) {
      setError(errorText(failure, t))
    } finally {
      setBusy(false)
    }
  }

  return (
    <section className="card" aria-labelledby="workspace-telegram-title">
      <h3 id="workspace-telegram-title">{t('workspaceSession.telegramTitle')}</h3>
      <button type="button" className="btn btn-secondary" onClick={begin} disabled={busy}>
        {t(setup?.ticket ? 'workspaceSession.telegramNewLink' : 'workspaceSession.telegramGetLink')}
      </button>
      {awaitingBot && <>
        <p><a href={setup.url} target="_blank" rel="noopener noreferrer">{t('workspaceSession.telegramOpenBot')}</a></p>
        <p role="status" className="muted">{t('workspaceSession.telegramAwaitingBot')}</p>
      </>}
      {verified && <form onSubmit={connect}>
        <p role="status" className="success">{t('workspaceSession.telegramVerified')}</p>
        {setup.channels?.length > 0 && <div className="form-group">
          <label htmlFor="workspace-telegram-existing">{t('workspaceSession.telegramExisting')}</label>
          <select id="workspace-telegram-existing" className="form-control"
            value={setup.channels.some((item) => item.id === channel) ? channel : ''}
            onChange={(event) => chooseChannel(event.target.value)}>
            <option value="">{t('common.select')}</option>
            {setup.channels.map((item) => <option key={item.id} value={item.id}>{item.title}</option>)}
          </select>
        </div>}
        <p className="muted">{t('workspaceSession.telegramInstructions', { bot: setup.bot })}</p>
        <div className="form-group">
          <label htmlFor="workspace-telegram-channel">{t('workspaceSession.telegramChannel')}</label>
          <input id="workspace-telegram-channel" className="form-control" required maxLength={255}
            value={channel} onChange={(event) => chooseChannel(event.target.value)} />
        </div>
        <button type="submit" className="btn" disabled={busy || !channel.trim()}>{t('wizard.createBridge')}</button>
      </form>}
      {setup?.state === 'connected' && <p role="status" className="success">
        {t('workspaceSession.telegramConnected', { channel: setup.channel_title })}
      </p>}
      {busy && <p role="status" className="muted">{t('common.loading')}</p>}
      {statusUnavailable && <p className="muted">{t('workspaceSession.telegramStatusUnavailable')}</p>}
      {error && <p role="alert" className="error">{error}</p>}
    </section>
  )
}
