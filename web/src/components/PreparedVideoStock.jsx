import { useEffect, useRef, useState } from 'react'
import { Link } from 'react-router-dom'
import { getReadyPreparationReview, prepareReadyRelease, saveReadyPreparationReview } from '../adapters/agent'
import { listChannelRegistry } from '../adapters/channels'
import { getVideoScheduleBridges } from '../adapters/video'
import { useI18n } from '../i18n'

export const preparedVideoMode = 'prepared_video'
const uuid = /^[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}$/i
const reviewHash = /^[a-f0-9]{64}$/
const scopeDenied = (failure) => failure.status === 401 || failure.status === 403
const stateKeys = new Set(['preparing', 'awaiting_review', 'produced', 'ready', 'rejected', 'invalidated', 'claimed', 'pending', 'failed', 'cancelled'])

function currentKey(storageKey) {
  try {
    return sessionStorage.getItem(storageKey) || ''
  } catch {
    return ''
  }
}

function persistKey(storageKey, value) {
  try {
    if (value) sessionStorage.setItem(storageKey, value)
    else sessionStorage.removeItem(storageKey)
  } catch {
    // The request keeps its key in memory if browser storage is unavailable.
  }
}

function reviewError(t, failure) {
  if (failure.status === 404) return t('readyBuffer.stock.unavailable')
  if (failure.status === 409) return t('readyBuffer.stock.conflict')
  return t(`readyBuffer.reason.${failure.code}`, {
    defaultValue: t(`api.error.${failure.code}`, { defaultValue: t('readyBuffer.failed') }),
  })
}

function statusText(t, status) {
  return t(stateKeys.has(status) ? `readyBuffer.stock.${status}` : 'readyBuffer.stock.pending')
}

function ReviewedOutputs({ workspaceId, outputs, bridges }) {
  const { t } = useI18n()
  return <ul className="ready-stock-outputs">
    {outputs.map(output => {
      const language = ['en', 'ru'].includes(output.language)
        ? t(`videoVoice.language.${output.language}`) : output.language
      const versionLink = uuid.test(output.project_id) && Number.isSafeInteger(output.version) && output.version > 0
        ? `/workspaces/${encodeURIComponent(workspaceId)}/content/videos/${output.project_id}?version=${output.version}`
        : null
      return <li key={output.content_item_id}>
        <h5>{language} · {t('video.version', { version: output.version })}</h5>
        <p className="ready-stock-caption">{output.text}</p>
        {!!output.bridge_ids?.length && <ul aria-label={t('readyBuffer.outcome.channels')}>
          {output.bridge_ids.map(id => {
            const bridge = bridges.get(id)
            return <li key={id}>{bridge?.title || id}</li>
          })}
        </ul>}
        {!!output.frame_sources?.length && <ul aria-label={t('readyBuffer.stock.attribution')}>
          {output.frame_sources.map((frame, index) => <li key={frame.asset_id || index}>
            {[frame.credit, frame.creator, frame.license].filter(Boolean).join(' · ')}
          </li>)}
        </ul>}
        {versionLink && <Link to={versionLink}>{t('readyBuffer.stock.openVersion')}</Link>}
      </li>
    })}
  </ul>
}

function DecisionForm({ approvalBlocked, disabled, onDecision }) {
  const { t } = useI18n()
  const [decision, setDecision] = useState('')
  const [facts, setFacts] = useState('')
  const [rights, setRights] = useState(false)
  const valid = decision === 'rejected' || (decision === 'approved' && !approvalBlocked && facts && rights)
  return <form className="ready-release-buffer-form" onSubmit={event => {
    event.preventDefault()
    if (!disabled && valid) onDecision(decision === 'rejected' ? { decision } : {
      decision, facts, rights_and_attribution_confirmed: true,
    })
  }}>
    <fieldset disabled={disabled}>
      <legend>{t('readyBuffer.stock.editorialDecision')}</legend>
      <label>{t('readyBuffer.stock.decision')}
        <select required value={decision} onChange={event => {
          setDecision(event.target.value)
          setFacts('')
          setRights(false)
        }}>
          <option value="">{t('readyBuffer.stock.selectDecision')}</option>
          <option value="approved" disabled={approvalBlocked}>{t('readyBuffer.stock.approve')}</option>
          <option value="rejected">{t('readyBuffer.stock.reject')}</option>
        </select>
      </label>
      {decision === 'approved' && <>
        <label>{t('readyBuffer.stock.facts')}
          <select required value={facts} onChange={event => setFacts(event.target.value)}>
            <option value="">{t('readyBuffer.stock.selectFacts')}</option>
            <option value="verified">{t('readyBuffer.stock.verified')}</option>
            <option value="no_factual_claims">{t('readyBuffer.stock.noFactualClaims')}</option>
          </select>
        </label>
        <label className="ready-release-buffer-toggle"><input required type="checkbox" checked={rights}
          onChange={event => setRights(event.target.checked)} />{t('readyBuffer.stock.rights')}</label>
      </>}
      <button className="btn" type="submit" disabled={!valid}>{t('readyBuffer.stock.saveDecision')}</button>
    </fieldset>
  </form>
}

export default function PreparedVideoStock({ workspaceId, actor, task, state, runs, refresh, disabled, onBusy, onRefresh, onAccessLost }) {
  const { locale, t } = useI18n()
  const storageKey = JSON.stringify(['postbridge-ready-prepare', workspaceId, actor, task.id])
  const [key, setKey] = useState(() => currentKey(storageKey))
  const [selection, setSelection] = useState(null)
  const [review, setReview] = useState(null)
  const [bridges, setBridges] = useState(new Map())
  const [recent, setRecent] = useState(null)
  const [readBusy, setReadBusy] = useState(false)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const [notice, setNotice] = useState('')
  const [reload, setReload] = useState(0)
  const [attempt, setAttempt] = useState(0)
  const writing = useRef(false)
  const callbacks = useRef({ onBusy, onAccessLost })
  callbacks.current = { onBusy, onAccessLost }

  useEffect(() => {
    if (!selection) return undefined
    const controller = new AbortController()
    setReview(null)
    setReadBusy(true)
    getReadyPreparationReview(workspaceId, task.id, selection.run_id, controller.signal).then(result => {
      if (controller.signal.aborted) return
      if (result?.run_id !== selection.run_id || result.release_id !== selection.release_id) {
        setError(t('readyBuffer.stock.unavailable'))
        return
      }
      setReview(result)
      if (Array.isArray(result.outputs) && result.outputs.some(output => output.bridge_ids?.length)) {
        listChannelRegistry(workspaceId).then(({ items }) => {
          const source = items?.find(channel => channel.platform === 'postbridge'
            && channel.platform_channel_id === `pb/${workspaceId}`)
          if (source && !controller.signal.aborted) return getVideoScheduleBridges(workspaceId, source.id)
          return null
        }).then(data => {
          if (!controller.signal.aborted) setBridges(new Map((data?.items || []).map(bridge => [bridge.id, bridge])))
        }).catch(failure => {
          if (controller.signal.aborted) return
          if (scopeDenied(failure)) callbacks.current.onAccessLost(failure)
          else setBridges(new Map())
        })
      }
    }).catch(failure => {
      if (controller.signal.aborted) return
      if (scopeDenied(failure)) callbacks.current.onAccessLost(failure)
      else setError(reviewError(t, failure))
    }).finally(() => { if (!controller.signal.aborted) setReadBusy(false) })
    return () => controller.abort()
  }, [workspaceId, task.id, selection, reload, refresh, t])

  const start = () => {
    if (disabled || writing.current) return false
    writing.current = true
    setBusy(true)
    onBusy(true)
    setError('')
    setNotice('')
    return true
  }
  const done = () => {
    writing.current = false
    setBusy(false)
    callbacks.current.onBusy(false)
  }
  const prepare = async () => {
    if (!start()) return
    const requestKey = key || currentKey(storageKey) || crypto.randomUUID()
    persistKey(storageKey, requestKey)
    setKey(requestKey)
    try {
      const run = await prepareReadyRelease(workspaceId, task.id, requestKey)
      if (!uuid.test(run?.id) || !uuid.test(run?.ready_buffer_release_id)) throw new Error('Unconfirmed preparation')
      setRecent({ run_id: run.id, release_id: run.ready_buffer_release_id, status: 'preparing', created_at: run.created_at })
      persistKey(storageKey, '')
      setKey('')
      setNotice(t('readyBuffer.stock.preparationStarted'))
      onRefresh()
    } catch (failure) {
      if (scopeDenied(failure)) callbacks.current.onAccessLost(failure)
      else {
        setError(failure.status === 409 ? t('readyBuffer.stock.prepareConflict')
          : failure.status && failure.status < 500 ? reviewError(t, failure) : t('readyBuffer.stock.prepareUnknown'))
        if (failure.status === 409) onRefresh()
      }
    } finally { done() }
  }
  const recordDecision = async payload => {
    if (!reviewHash.test(review?.review_hash) || !start()) return
    const expected = review.review_hash
    try {
      const result = await saveReadyPreparationReview(workspaceId, task.id, selection.run_id, {
        ...payload, expected_review_hash: expected,
      })
      const receipt = result?.review || result
      if (receipt?.review_hash !== expected || receipt.decision !== payload.decision || result.run_id !== selection.run_id
        || result.release_id !== selection.release_id) throw new Error('Unconfirmed editorial decision')
      setNotice(t('readyBuffer.stock.decisionSaved'))
      setReview(null)
      setAttempt(n => n + 1)
      onRefresh()
    } catch (failure) {
      if (scopeDenied(failure)) {
        setReview(null)
        callbacks.current.onAccessLost(failure)
      } else {
        if (failure.status === 409 || failure.status === 404) {
          setReview(null)
          setAttempt(n => n + 1)
          if (failure.status === 404) setSelection(null)
          onRefresh()
        }
        setError(reviewError(t, failure))
      }
    } finally { done() }
  }

  const savedRuns = runs.flatMap(run => {
    const marker = run.video_execution?.input_snapshot
    if (run.agent_task_id !== task.id || run.video_execution?.task_id !== task.id
      || marker?.created_by !== actor || marker?.ready_buffer_source_mode !== preparedVideoMode
      || marker.ready_buffer_preparation !== true || !uuid.test(run.id)
      || !uuid.test(marker.ready_buffer_release_id)) return []
    const status = run.status === 'awaiting_review' ? 'produced' : run.status === 'queued' || run.status === 'running'
      ? 'preparing' : run.status
    return [{ run_id: run.id, release_id: marker.ready_buffer_release_id, status,
      created_at: run.created_at, reason: run.error_code }]
  })
  const preparations = recent && !savedRuns.some(item => item.run_id === recent.run_id) ? [recent, ...savedRuns] : savedRuns
  const outputs = Array.isArray(review?.outputs) ? review.outputs : []
  const actionable = ['preparing', 'awaiting_review'].includes(review?.status) && !review.review?.decision
    && !review.decision && reviewHash.test(review.review_hash) && outputs.length > 0
    && outputs.every(output => uuid.test(output.content_item_id) && uuid.test(output.revision_id)
      && uuid.test(output.final_asset_id) && Number.isSafeInteger(output.version) && output.version > 0
      && typeof output.text === 'string')
  const full = state.preparing + state.issues_ready >= state.horizon

  return <div className="ready-stock">
    {task.status === 'active' && (!full || key) && <button className="btn" type="button" disabled={disabled || busy}
      onClick={() => void prepare()}>{t(key ? 'readyBuffer.stock.retryPrepare' : 'readyBuffer.stock.prepare')}</button>}
    {error && <p className="error" role="alert">{error}</p>}
    {notice && <p role="status">{notice}</p>}
    {preparations.length > 0 && <ul className="ready-stock-preparations">
      {preparations.map(item => <li key={item.run_id}>
        <div>
          <strong>{statusText(t, review?.run_id === item.run_id ? (actionable ? 'awaiting_review' : review.status) : item.status)}</strong>
          {item.created_at && <time dateTime={item.created_at}> · {new Date(item.created_at).toLocaleString(locale)}</time>}
          {item.reason && <p>{t(`readyBuffer.reason.${item.reason}`, { defaultValue: t(`api.error.${item.reason}`, { defaultValue: t('readyBuffer.stock.pending') }) })}</p>}
        </div>
        <button type="button" className="btn btn-secondary" disabled={busy || disabled}
          onClick={() => {
            setError('')
            setNotice('')
            setSelection(item)
            setReload(n => n + 1)
          }}>{t('readyBuffer.stock.review')}</button>
      </li>)}
    </ul>}
    {selection && <section className="ready-stock-review" aria-label={t('readyBuffer.stock.reviewTitle')} aria-busy={readBusy}>
      <div className="inline-actions">
        <h4>{t('readyBuffer.stock.reviewTitle')}</h4>
        <button type="button" className="btn btn-secondary" disabled={busy} onClick={() => {
          setSelection(null)
          setReview(null)
        }}>{t('common.close')}</button>
      </div>
      {readBusy && <p role="status">{t('common.loading')}</p>}
      {review && <p role="status">{statusText(t, actionable ? 'awaiting_review' : review.status)}</p>}
      {review?.reason && <p>{t(`readyBuffer.reason.${review.reason}`, {
        defaultValue: t(`api.error.${review.reason}`, { defaultValue: t('readyBuffer.stock.pending') }),
      })}</p>}
      {!disabled && outputs.length > 0 && <ReviewedOutputs workspaceId={workspaceId} outputs={outputs} bridges={bridges} />}
      {actionable && <DecisionForm key={`${review.review_hash}:${attempt}`} approvalBlocked={Boolean(review.reason)}
        disabled={disabled || busy || readBusy}
        onDecision={value => void recordDecision(value)} />}
    </section>}
  </div>
}
