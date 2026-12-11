import { useEffect, useId, useRef, useState } from 'react'
import { useNavigate } from 'react-router-dom'
import { getOnecFreshDraftImport, importOnecFreshDraft } from '../adapters/externalApps'
import { useI18n } from '../i18n'
import { useWorkspaceSwitchGuard } from './WorkspaceNavigation'

const format = '1c-fresh-item.v1'
const maxBytes = 64 * 1024
const itemFields = new Set(['version', 'request_id', 'item_id', 'kind', 'name', 'description'])
const uuid = /^[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}$/i

function parseItem(source) {
  if (new TextEncoder().encode(source).length > maxBytes) return { error: 'tooLarge' }
  let item
  try {
    item = JSON.parse(source.replace(/^\uFEFF/, ''))
  } catch {
    return { error: 'brokenJson' }
  }
  if (!item || Array.isArray(item) || typeof item !== 'object'
    || item.version !== format || typeof item.request_id !== 'string' || !uuid.test(item.request_id)
    || typeof item.item_id !== 'string' || !/^[a-z0-9_-]{1,128}$/i.test(item.item_id.trim())
    || !['product', 'service'].includes(item.kind)
    || typeof item.name !== 'string' || !item.name.trim() || /[\r\n]/.test(item.name.trim())
    || Array.from(item.name.trim()).length > 256
    || (item.description != null && (typeof item.description !== 'string'
      || Array.from(item.description.trim()).length > 5000))
    || Object.keys(item).some(field => !itemFields.has(field))) return { error: 'invalidItem' }
  return { item }
}

function importError(failure) {
  if ([401, 403].includes(failure.status)) return 'forbidden'
  if ([404, 405].includes(failure.status)) return 'unavailable'
  if (failure.status === 422) return 'invalidItem'
  if (failure.code === 'MCP_IDEMPOTENCY_CONFLICT') return 'conflict'
  if (failure.status === 402) return 'quota'
  return 'unconfirmed'
}

export default function OnecFreshDraftImport({ workspaceId }) {
  const { t } = useI18n()
  const navigate = useNavigate()
  const id = useId()
  const lifetime = useRef(null)
  const sending = useRef(false)
  const [available, setAvailable] = useState(false)
  const [source, setSource] = useState('')
  const [reading, setReading] = useState(false)
  const [submitting, setSubmitting] = useState(false)
  const [error, setError] = useState('')
  useWorkspaceSwitchGuard({ busy: submitting })

  useEffect(() => {
    const controller = new AbortController()
    lifetime.current = controller
    queueMicrotask(async () => {
      if (controller.signal.aborted) return
      const result = await getOnecFreshDraftImport(workspaceId, controller.signal).catch(() => null)
      if (!controller.signal.aborted) setAvailable(result?.enabled === true)
    })
    return () => controller.abort()
  }, [workspaceId])

  const readFile = async event => {
    const file = event.target.files?.[0]
    event.target.value = ''
    if (!file) return
    const signal = lifetime.current.signal
    setSource('')
    setError('')
    if (file.size > maxBytes) {
      setError('tooLarge')
      return
    }
    setReading(true)
    try {
      const text = await file.text()
      if (signal.aborted) return
      const result = parseItem(text)
      if (result.error) setError(result.error)
      else setSource(text)
    } catch {
      if (!signal.aborted) setError('fileRead')
    } finally {
      if (!signal.aborted) setReading(false)
    }
  }

  const submit = async event => {
    event.preventDefault()
    if (!available || reading || sending.current) return
    const parsed = parseItem(source)
    if (parsed.error) {
      setError(parsed.error)
      return
    }
    sending.current = true
    setSubmitting(true)
    setError('')
    const signal = lifetime.current.signal
    try {
      const result = await importOnecFreshDraft(workspaceId, parsed.item, signal)
      if (signal.aborted) return
      const postId = result?.post_reference?.id
      const expected = `/workspaces/${encodeURIComponent(workspaceId)}/content/${postId}`
      if (typeof postId !== 'string' || !uuid.test(postId) || result.route !== expected) {
        setError('unconfirmed')
        return
      }
      navigate(expected)
    } catch (failure) {
      if (signal.aborted) return
      const reason = importError(failure)
      setError(reason)
      if (reason === 'forbidden' || reason === 'unavailable') {
        setAvailable(false)
        setSource('')
      }
    } finally {
      sending.current = false
      if (!signal.aborted) setSubmitting(false)
    }
  }

  if (!available && !error) return null
  return <section className="connector-detail-section" aria-labelledby={`${id}-heading`}>
    <h2 id={`${id}-heading`}>{t('connectors.onecImport.title')}</h2>
    {available && <form onSubmit={submit} aria-busy={reading || submitting}>
      <p id={`${id}-hint`}>{t('connectors.onecImport.hint')}</p>
      <fieldset className="connector-import-fields" disabled={reading || submitting}>
        <input id={`${id}-file`} className="connector-sr-only" type="file" accept=".json,application/json" onChange={readFile} />
        <label className="btn btn-secondary connector-import-upload" htmlFor={`${id}-file`}>{t('connectors.onecImport.file')}</label>
        <label htmlFor={`${id}-json`}>{t('connectors.onecImport.json')}</label>
        <textarea id={`${id}-json`} rows={6} value={source} spellCheck={false} aria-describedby={`${id}-hint`}
          onChange={event => {
            setSource(event.target.value)
            setError('')
          }} />
        <div className="connector-actions">
          <button type="submit" className="btn" disabled={!source.trim()}>{t('connectors.onecImport.submit')}</button>
        </div>
      </fieldset>
    </form>}
    {error && <p role="alert" className="error">{t(`connectors.onecImport.error.${error}`)}</p>}
  </section>
}
