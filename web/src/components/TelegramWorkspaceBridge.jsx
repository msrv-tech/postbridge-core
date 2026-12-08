import { useState } from 'react'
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

function errorText(error, t) {
  const code = Object.keys(errorKeys).find((key) => error.code === key || error.code?.endsWith(`_${key}`))
  return code ? t(errorKeys[code]) : error.message
}

export default function TelegramWorkspaceBridge({ endpoint, onConnected }) {
  const { t } = useI18n()
  const [setup, setSetup] = useState(null)
  const [channel, setChannel] = useState('')
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')

  async function begin() {
    setBusy(true)
    setError('')
    setSetup(null)
    try {
      const result = await api(`${endpoint}/start`, { method: 'POST' })
      const url = new URL(result.url)
      if (url.origin !== 'https://t.me' || !/^\/[A-Za-z0-9_]{5,32}$/.test(url.pathname)) {
        throw new Error(t('workspaceSession.telegramUnavailable'))
      }
      setSetup({ ...result, url: url.href })
    } catch (failure) {
      setError(errorText(failure, t))
    } finally {
      setBusy(false)
    }
  }

  async function connect(event) {
    event.preventDefault()
    if (busy || !setup || !channel.trim()) return
    setBusy(true)
    setError('')
    try {
      await api(`${endpoint}/connect`, {
        method: 'POST', body: JSON.stringify({ ticket: setup.ticket, channel_id: channel.trim() }),
      })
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
        {t(setup ? 'workspaceSession.telegramNewLink' : 'workspaceSession.telegramGetLink')}
      </button>
      {setup && <form onSubmit={connect}>
        <p><a href={setup.url} target="_blank" rel="noopener noreferrer">{t('workspaceSession.telegramOpenBot')}</a></p>
        <p className="muted">{t('workspaceSession.telegramInstructions', { bot: setup.bot })}</p>
        <div className="form-group">
          <label htmlFor="workspace-telegram-channel">{t('workspaceSession.telegramChannel')}</label>
          <input id="workspace-telegram-channel" className="form-control" required maxLength={255}
            value={channel} onChange={(event) => setChannel(event.target.value)} />
        </div>
        <button type="submit" className="btn" disabled={busy || !channel.trim()}>{t('wizard.createBridge')}</button>
      </form>}
      {busy && <p role="status" className="muted">{t('common.loading')}</p>}
      {error && <p role="alert" className="error">{error}</p>}
    </section>
  )
}
