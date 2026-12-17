import { useEffect, useId, useRef, useState } from 'react'
import { getVideoGenerationMode, setVideoGenerationMode } from '../adapters/admin'
import { useI18n } from '../i18n'
import './AdminVideoGenerationMode.css'

const modes = { openai: 'OpenAI', gemini: 'Gemini' }
const reasonLimit = 500

function isChange(value) {
  return value && Object.hasOwn(modes, value.mode) && Number.isSafeInteger(value.revision) && value.revision >= 0
    && (value.previous_mode == null || Object.hasOwn(modes, value.previous_mode))
    && [value.reason, value.actor_user_id, value.changed_at].every(field => field == null || typeof field === 'string')
}

function isStatus(value) {
  return isChange(value?.current) && typeof value.rollout_configured === 'boolean'
    && Array.isArray(value.history) && value.history.every(isChange)
}

const forbidden = failure => [401, 403].includes(failure.status)

function ChangeDetails({ change, locale, t }) {
  const time = change.changed_at && new Date(change.changed_at)
  return <>
    {change.reason && <p className="admin-video-mode-reason">{change.reason}</p>}
    {(change.actor_user_id || time) && <p className="muted admin-video-mode-actor">
      {change.actor_user_id && <span>{t('admin.videoMode.actor', { actor: change.actor_user_id })}</span>}
      {time && Number.isFinite(time.getTime()) && <time dateTime={change.changed_at}>{time.toLocaleString(locale)}</time>}
    </p>}
  </>
}

export default function AdminVideoGenerationMode() {
  const { t, locale } = useI18n()
  const id = useId()
  const lifetime = useRef(null)
  const request = useRef(false)
  const [status, setStatus] = useState(null)
  const [mode, setMode] = useState('')
  const [reason, setReason] = useState('')
  const [pending, setPending] = useState(null)
  const [busy, setBusy] = useState(true)
  const [error, setError] = useState('')
  const [applied, setApplied] = useState(null)

  function showStatus(next) {
    setStatus(next)
    setMode(next.current.mode)
    setReason('')
    setPending(null)
  }

  async function load(signal, message = '') {
    setBusy(true)
    setError(message)
    setStatus(null)
    setApplied(null)
    try {
      const result = await getVideoGenerationMode(signal)
      if (!isStatus(result)) throw new Error('Invalid generation mode')
      if (!signal.aborted) showStatus(result)
    } catch (failure) {
      if (!signal.aborted) setError(forbidden(failure) ? 'forbidden' : 'loadFailed')
    } finally {
      if (!signal.aborted) setBusy(false)
    }
  }

  useEffect(() => {
    const controller = new AbortController()
    lifetime.current = controller
    queueMicrotask(() => { if (!controller.signal.aborted) void load(controller.signal) })
    return () => controller.abort()
  }, [])

  const trimmedReason = reason.trim()
  const reasonTooLong = Array.from(trimmedReason).length > reasonLimit
  const canSave = status && mode !== status.current.mode && trimmedReason && !reasonTooLong

  async function save(event) {
    event.preventDefault()
    if (busy || request.current || (!pending && !canSave)) return
    const signal = lifetime.current.signal
    const intent = pending || { mode, expected_revision: status.current.revision, reason: trimmedReason, request_id: crypto.randomUUID() }
    request.current = true
    setPending(intent)
    setBusy(true)
    setError('')
    setApplied(null)
    try {
      const result = await setVideoGenerationMode(intent, signal)
      if (!isStatus(result?.current) || !isChange(result.applied)
        || result.applied.mode !== intent.mode || result.applied.revision !== intent.expected_revision + 1
        || result.applied.reason !== intent.reason || result.current.current.revision < result.applied.revision) {
        throw new Error('Unconfirmed generation mode change')
      }
      if (signal.aborted) return
      showStatus(result.current)
      setApplied(result.applied.revision)
    } catch (failure) {
      if (signal.aborted) return
      if (failure.status === 409) {
        setPending(null)
        await load(signal, 'conflict')
      } else if (forbidden(failure)) {
        setStatus(null)
        setPending(null)
        setReason('')
        setError('forbidden')
      } else if (failure.status === 422) {
        setPending(null)
        setError('invalid')
      } else {
        setError('unconfirmed')
      }
    } finally {
      request.current = false
      if (!signal.aborted) setBusy(false)
    }
  }

  const change = status?.current
  return <section className="card admin-video-mode" aria-labelledby={`${id}-heading`} aria-busy={busy}>
    <h2 id={`${id}-heading`}>{t('admin.videoMode.title')}</h2>
    {!change && busy && <p role="status">{t('common.loading')}</p>}
    {error && <p className="error" role="alert">{t(`admin.videoMode.error.${error}`)}</p>}
    {error === 'loadFailed' && <button className="btn btn-secondary" type="button" disabled={busy}
      onClick={() => void load(lifetime.current.signal)}>{t('common.refresh')}</button>}
    {change && <>
      <div>
        <p><strong>{t('admin.videoMode.current', { mode: modes[change.mode], revision: change.revision })}</strong></p>
        <ChangeDetails change={change} locale={locale} t={t} />
      </div>
      <p className="muted">{t(status.rollout_configured ? 'admin.videoMode.scopeConfigured' : 'admin.videoMode.scopeEmpty')}</p>
      {status.rollout_configured && <p className="muted">{t('admin.videoMode.gateway')}</p>}
      <form className="admin-video-mode-form" onSubmit={save}>
        <fieldset disabled={busy || Boolean(pending)}>
          <div className="form-group">
            <label htmlFor={`${id}-provider`}>{t('admin.videoMode.provider')}</label>
            <select id={`${id}-provider`} value={mode} onChange={event => {
              setMode(event.target.value)
              setApplied(null)
            }}>
              <option value="openai">OpenAI</option>
              <option value="gemini">Gemini</option>
            </select>
          </div>
          <div className="form-group">
            <label htmlFor={`${id}-reason`}>{t('admin.videoMode.reason')}</label>
            <textarea id={`${id}-reason`} value={reason} onChange={event => setReason(event.target.value)} rows={2}
              required aria-invalid={reasonTooLong} aria-describedby={reasonTooLong ? `${id}-limit` : undefined} />
            {reasonTooLong && <p id={`${id}-limit`} className="error">{t('admin.videoMode.reasonLimit', { limit: reasonLimit })}</p>}
          </div>
        </fieldset>
        <button className="btn" type="submit" disabled={busy || (!pending && !canSave)}>
          {t(busy ? 'common.saving' : pending ? 'admin.videoMode.retry' : 'common.save')}
        </button>
      </form>
      {applied !== null && <p role="status">{t('admin.videoMode.saved', { revision: applied })}</p>}
      <details>
        <summary>{t('admin.videoMode.history')}</summary>
        {status.history.length === 0 ? <p className="muted">{t('admin.videoMode.empty')}</p> : <ol className="admin-video-mode-history">
          {status.history.map(entry => <li key={entry.revision}>
            <strong>{t('admin.videoMode.transition', { from: modes[entry.previous_mode], to: modes[entry.mode], revision: entry.revision })}</strong>
            <ChangeDetails change={entry} locale={locale} t={t} />
          </li>)}
        </ol>}
      </details>
    </>}
  </section>
}
