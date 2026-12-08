import { useEffect, useId, useRef, useState } from 'react'
import { getReadyReleaseBuffer, listAgentTasks, saveReadyReleaseBuffer } from '../adapters/agent'
import { useI18n } from '../i18n'
import { useWorkspaceSwitchGuard } from './WorkspaceNavigation'
import PreparedVideoStock, { preparedVideoMode } from './PreparedVideoStock'
import './ReadyReleaseBuffer.css'

const uuid = /^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$/i
const stages = new Set(['materials', 'production', 'budget', 'approval', 'format', 'delivery'])
const outcomeStates = new Set(['waiting', 'recovering', 'delivered', 'missed', 'verification_required'])
const noticeStates = new Set(['pending', 'queued', 'recipient_unavailable'])

export function supportsReadyReleaseBuffer(task, kind) {
  return uuid.test(task?.id) && Boolean(task.schedule_cron) && (kind === 'video' || Boolean(task.task_config?.editorial_media))
}

function matchingSourceTasks(tasks, schedule, kind) {
  return tasks.filter(task => {
    const policy = task.task_config?.materials?.source
    return task.mode === 'topic_scout' && task.status !== 'archived' && task.channel_id === schedule.channel_id
      && policy && (kind === 'video'
        ? task.id === schedule.task_config?.material_source_task_id
        : policy.min_frames === 1)
  })
}

const probeKey = probe => JSON.stringify([probe.source_id, probe.query])

function sourceProbes(task) {
  const policy = task?.task_config?.materials?.source
  const providers = Array.isArray(policy?.providers) ? policy.providers : [policy?.provider]
  const queries = Array.isArray(policy?.queries) ? policy.queries : []
  const pairs = providers.filter(Boolean).flatMap(source_id => queries.map(query => ({ source_id, query })))
  return new Map(pairs.map(probe => [probeKey(probe), probe]))
}

function supportsPreparedVideo(task, kind) {
  const config = task.task_config
  return kind === 'video' && task.mode === 'video_autopilot' && task.status === 'active' && Boolean(task.next_run_at)
    && config?.auto_publication?.confirmed === true
    && config.production_lead_minutes > 0 && !config.material_source_task_id && config.material_folder == null
    && config.video?.mode === 'autopilot' && !config.video.scenes?.some(scene => scene.asset_id || scene.speech_asset_id)
}

function readStatus(value) {
  if (value?.enabled === false) return value
  if (value?.enabled !== true) throw new Error('Invalid ready buffer response')
  const prepared = value.settings?.source_mode === preparedVideoMode
  const sourceCount = prepared ? value.awaiting_review : value.materials_ready
  if ((!prepared && !Array.isArray(value.settings?.sources))
    || ![value.horizon, sourceCount, value.preparing, value.issues_ready].every(
      count => Number.isSafeInteger(count) && count >= 0)) throw new Error('Invalid ready buffer response')
  return value
}

function releaseReason(t, code) {
  return t(`readyBuffer.reason.${code}`, {
    defaultValue: t(`api.error.${code}`, { defaultValue: code }),
  })
}

function ReleaseDetails({ record, children }) {
  const { t } = useI18n()
  return <dl className="ready-release-buffer-details">
    {children}
    {stages.has(record.stage) && <><dt>{t('readyBuffer.outcome.stage')}</dt><dd>{t(`readyBuffer.stage.${record.stage}`)}</dd></>}
    {record.reason && <><dt>{t('readyBuffer.outcome.reason')}</dt><dd>{releaseReason(t, record.reason)}</dd></>}
    {record.action && <><dt>{t('readyBuffer.outcome.action')}</dt>
      <dd>{t(`readyBuffer.action.${record.action}`, { defaultValue: record.action })}</dd></>}
  </dl>
}

function ReleaseOutcomes({ recovery, outcome }) {
  const { locale, t } = useI18n()
  const recovering = recovery?.state === 'recovering'
  const hasOutcome = outcomeStates.has(outcome?.state)
  if (!recovering && !hasOutcome) return null

  const channels = hasOutcome && Array.isArray(outcome.channels) ? outcome.channels.filter(channel => channel?.title) : []
  const time = value => {
    const date = typeof value === 'string' ? new Date(value) : null
    if (!date || !Number.isFinite(date.getTime())) return null
    return <time dateTime={value}>{new Intl.DateTimeFormat(locale, {
      year: 'numeric', month: 'short', day: 'numeric', hour: 'numeric', minute: '2-digit', timeZoneName: 'short',
    }).format(date)}</time>
  }
  const slot = hasOutcome && time(outcome.slot_at)
  const deadline = hasOutcome && time(outcome.deadline_at)

  return <div className="ready-release-buffer-outcomes">
    {recovering && <section aria-label={t('readyBuffer.outcome.current')}>
      <h4>{t('readyBuffer.outcome.current')}</h4>
      <ReleaseDetails record={recovery} />
    </section>}
    {hasOutcome && <section aria-label={t('readyBuffer.outcome.latest')}>
      <h4>{t('readyBuffer.outcome.latest')}</h4>
      <strong>{t(`readyBuffer.outcome.state.${outcome.state}`)}</strong>
      <ReleaseDetails record={outcome}>
        {slot && <><dt>{t('readyBuffer.outcome.slot')}</dt><dd>{slot}</dd></>}
        {deadline && <><dt>{t('readyBuffer.outcome.deadline')}</dt><dd>{deadline}</dd></>}
        {channels.length > 0 && <>
          <dt>{t('readyBuffer.outcome.channels')}</dt>
          <dd><ul>{channels.map(channel => <li key={channel.id}>
            {channel.title}{channel.platform && <> · {t(`platform.${channel.platform}`, { defaultValue: channel.platform })}</>}
          </li>)}</ul></dd>
        </>}
      </ReleaseDetails>
      {noticeStates.has(outcome.notice_state) && <p className="ready-release-buffer-notice">
        {t(`readyBuffer.notice.${outcome.notice_state}`)}
      </p>}
    </section>}
  </div>
}

function BufferStatus({ state, prepared }) {
  const { t } = useI18n()
  const shortage = state.last_shortage
  return <>
    <dl className="ready-release-buffer-counts">
      <div><dt>{t('readyBuffer.horizon')}</dt><dd>{state.horizon}</dd></div>
      {prepared ? <div><dt>{t('readyBuffer.stock.awaiting_review')}</dt><dd>{state.awaiting_review}</dd></div>
        : <div><dt>{t('readyBuffer.materials')}</dt><dd>{state.materials_ready}</dd></div>}
      <div><dt>{t('readyBuffer.preparing')}</dt><dd>{prepared ? Math.max(0, state.preparing - state.awaiting_review) : state.preparing}</dd></div>
      <div><dt>{t('readyBuffer.ready')}</dt><dd>{state.issues_ready}</dd></div>
    </dl>
    {shortage?.code && <div className="ready-release-buffer-shortage" role="status">
      <strong>{t('readyBuffer.shortage', { count: shortage.slots_missing })}</strong>
      {stages.has(shortage.stage) && <div>{t(`readyBuffer.stage.${shortage.stage}`)}</div>}
      <div>{releaseReason(t, shortage.code)}</div>
      {shortage.attempts > 0 && <div>{t('readyBuffer.attempts', { count: shortage.attempts })}</div>}
    </div>}
    <ReleaseOutcomes recovery={state.current_recovery} outcome={state.last_outcome} />
  </>
}

export default function ReadyReleaseBuffer({ workspaceId, task, user, kind, runs = [] }) {
  const { t } = useI18n()
  const id = useId()
  const actor = user?.user_id || user?.id
  // The editorial list omits the schedule owner. Its authenticated PUT is authoritative.
  const ownerKnown = kind === 'video' || Boolean(task.created_by)
  const member = user?.workspaces?.some(workspace => workspace.id === workspaceId)
  const [state, setState] = useState(null)
  const [missing, setMissing] = useState(false)
  const [loading, setLoading] = useState(true)
  const [denied, setDenied] = useState(false)
  const [error, setError] = useState(null)
  const [busy, setBusy] = useState(false)
  const [stockBusy, setStockBusy] = useState(false)
  const [sourceTasks, setSourceTasks] = useState([])
  const [draft, setDraft] = useState(null)
  const [refresh, setRefresh] = useState(0)
  const request = useRef(false)
  const canEdit = Boolean(actor && member && !denied && task.status !== 'archived'
    && (!ownerKnown || task.created_by === actor))
  const prepared = state?.enabled && state.settings?.source_mode === preparedVideoMode
  const stockSupported = state?.prepared_video_supported === true
  const canSetPrepared = stockSupported && supportsPreparedVideo(task, kind)
  const canEnable = canSetPrepared || kind === 'editorial' || Boolean(task.task_config?.material_source_task_id
    && task.task_config?.auto_publication && task.task_config?.production_lead_minutes)
  const actionsBusy = busy || stockBusy || loading
  const reload = () => setRefresh(previous => previous + 1)
  const reloadStock = () => {
    reload()
    window.dispatchEvent(new CustomEvent('postbridge-video-schedules-updated', { detail: { workspaceId } }))
  }
  const source = sourceTasks.find(item => item.id === draft?.material_source_task_id)
  const options = sourceProbes(source)

  useWorkspaceSwitchGuard({ busy: busy || stockBusy, dirty: Boolean(draft && canEdit) })
  useEffect(() => {
    const controller = new AbortController()
    setLoading(true)
    setMissing(false)
    setError(null)
    getReadyReleaseBuffer(workspaceId, task.id, controller.signal).then(result => {
      if (!controller.signal.aborted) setState(readStatus(result))
    }).catch(failure => {
      if (controller.signal.aborted) return
      setState(null)
      if (failure.status === 404) setMissing(true)
      else setError(failure)
      if (failure.status === 401 || failure.status === 403) {
        setDenied(true)
        setDraft(null)
      }
    }).finally(() => { if (!controller.signal.aborted) setLoading(false) })
    return () => controller.abort()
  }, [workspaceId, task.id, refresh])

  const begin = async () => {
    if (!canEdit || !canEnable || request.current) return
    request.current = true
    setBusy(true)
    setError(null)
    try {
      if (canSetPrepared) {
        setDraft({ source_mode: preparedVideoMode, horizon: state.settings?.horizon ?? 2 })
        return
      }
      const tasks = matchingSourceTasks((await listAgentTasks(workspaceId)).items || [], task, kind)
      const current = state.settings
      const selected = current?.material_source_task_id || (kind === 'video' ? task.task_config.material_source_task_id : '')
      const chosenTask = tasks.find(item => item.id === selected) || (!selected ? tasks[0] : null)
      const allowed = sourceProbes(chosenTask)
      const pairs = current?.sources?.map(probeKey) || [...allowed.keys()].slice(0, 1)
      setSourceTasks(tasks)
      setDraft({
        horizon: current?.horizon ?? 2,
        max_attempts: current?.max_attempts ?? 2,
        material_source_task_id: chosenTask?.id || '',
        sources: pairs,
        editorial_language: current?.editorial_language ?? 'en',
        generate_image: current?.generate_image ?? false,
      })
    } catch (failure) {
      setError(failure)
    } finally { request.current = false; setBusy(false) }
  }

  const save = async payload => {
    if (!canEdit || request.current) return
    request.current = true
    setBusy(true)
    setError(null)
    try {
      setState(readStatus(await saveReadyReleaseBuffer(workspaceId, task.id, payload)))
      setDraft(null)
    } catch (failure) {
      if ([401, 403].includes(failure.status)) {
        setDenied(true)
        setDraft(null)
      }
      setError(failure)
    } finally { request.current = false; setBusy(false) }
  }

  const change = (key, value) => setDraft(previous => ({ ...previous, [key]: value }))
  const chooseSource = value => {
    const probes = sourceProbes(sourceTasks.find(item => item.id === value))
    setDraft(previous => ({ ...previous, material_source_task_id: value, sources: [...probes.keys()].slice(0, 1) }))
  }
  const preparedDraft = draft?.source_mode === preparedVideoMode
  const sourcesValid = draft?.sources?.length > 0 && draft.sources.every(key => options.has(key))
  const remainingProbe = draft?.sources?.length < 24 && [...options.keys()].find(key => !draft.sources.includes(key))
  const submit = event => {
    event.preventDefault()
    if (preparedDraft) {
      void save({ enabled: true, source_mode: preparedVideoMode, horizon: Number(draft.horizon) })
      return
    }
    if (!sourcesValid) return
    const values = {
      enabled: true,
      horizon: Number(draft.horizon),
      max_attempts: Number(draft.max_attempts),
      sources: draft.sources.map(key => options.get(key)),
    }
    if (kind === 'editorial') {
      values.material_source_task_id = draft.material_source_task_id
      values.generate_image = draft.generate_image
      values.editorial_language = draft.editorial_language
    }
    void save(values)
  }

  if ((loading && !state) || missing) return null
  return <section className="ready-release-buffer" aria-labelledby={`${id}-heading`} aria-busy={actionsBusy}>
    <h3 id={`${id}-heading`}>{t('readyBuffer.title')}</h3>
    {prepared && <p>{t('readyBuffer.stock.mode')}</p>}
    {state?.enabled ? <BufferStatus state={state} prepared={prepared} /> : state && <p>{t('readyBuffer.disabled')}</p>}
    {prepared && stockSupported && canEdit && !draft && <PreparedVideoStock
      workspaceId={workspaceId} actor={actor} task={task} state={state} runs={runs} refresh={refresh}
      disabled={busy || loading} onBusy={setStockBusy} onRefresh={reloadStock} onAccessLost={failure => {
        setDenied(true)
        setError(failure)
        reload()
      }} />}
    {error && <p role="alert" className="error">{error.status === 403 || error.status === 401
      ? t('readyBuffer.noAccess')
      : t(`api.error.${error.code}`, { defaultValue: error.status ? error.message : t('readyBuffer.failed') })}</p>}
    {state && !canEdit && <p>{t(denied ? 'readyBuffer.noAccess' : 'readyBuffer.readOnly')}</p>}
    {state && !draft && canEdit && !ownerKnown && <p className="muted">{t('readyBuffer.ownerOnly')}</p>}
    {!draft && <div className="inline-actions">
      {state && canEdit && canEnable && <button type="button" className="btn btn-secondary" disabled={actionsBusy} onClick={begin}>
        {t(state.enabled ? 'readyBuffer.edit' : 'readyBuffer.configure')}
      </button>}
      {state?.enabled && canEdit && <button type="button" className="btn btn-secondary" disabled={actionsBusy}
        onClick={() => void save({ enabled: false })}>{t('readyBuffer.turnOff')}</button>}
      <button type="button" className="btn btn-secondary" disabled={actionsBusy} onClick={reload}>
        {t('common.refresh')}
      </button>
    </div>}
    {draft && canEdit && <form className="ready-release-buffer-form" onSubmit={submit}>
      <fieldset disabled={actionsBusy}>
        {preparedDraft ? <>
          <p>{t('readyBuffer.stock.mode')}</p>
          <label>{t('readyBuffer.horizon')}<input type="number" min="1" max="12" required
            value={draft.horizon} onChange={event => change('horizon', event.target.value)} /></label>
        </> : <>
        {kind === 'editorial' && <label>{t('readyBuffer.sourceTask')}
          <select required value={draft.material_source_task_id} onChange={event => chooseSource(event.target.value)}>
            <option value="">{t('readyBuffer.selectSource')}</option>
            {sourceTasks.map(item => <option key={item.id} value={item.id}>{item.goal_text}</option>)}
          </select>
        </label>}
        {kind === 'video' && source && <p>{t('readyBuffer.materialSource', { name: source.goal_text })}</p>}
        {source ? <>
          <div className="ready-release-buffer-fields">
            <label>{t('readyBuffer.horizon')}<input type="number" min="1" max="12" required
              value={draft.horizon} onChange={event => change('horizon', event.target.value)} /></label>
            <label>{t('readyBuffer.maxAttempts')}<input type="number" min="1" max="24" required
              value={draft.max_attempts} onChange={event => change('max_attempts', event.target.value)} /></label>
          </div>
          {draft.sources.map((key, index) => <div key={index} className="ready-release-buffer-probe">
            <label>{t('readyBuffer.probe', { index: index + 1 })}
              <select required value={options.has(key) ? key : ''} onChange={event => {
                const next = [...draft.sources]
                next[index] = event.target.value
                change('sources', next)
              }}>
                <option value="">{t('readyBuffer.selectProbe')}</option>
                {[...options].filter(([value]) => value === key || !draft.sources.includes(value))
                  .map(([value, probe]) => <option key={value} value={value}>{probe.source_id} · {probe.query}</option>)}
              </select>
            </label>
            {draft.sources.length > 1 && <button type="button" className="btn btn-secondary"
              aria-label={t('readyBuffer.removeProbe', { index: index + 1 })}
              onClick={() => change('sources', draft.sources.filter((_, n) => n !== index))}>{t('common.delete')}</button>}
          </div>)}
          {remainingProbe && <button type="button" className="btn btn-secondary"
            onClick={() => change('sources', [...draft.sources, remainingProbe])}>{t('readyBuffer.addProbe')}</button>}
          {kind === 'editorial' && <>
            <label>{t('readyBuffer.editorialLanguage')}<select value={draft.editorial_language}
              onChange={event => change('editorial_language', event.target.value)}>
              {['en', 'ru'].map(language => <option key={language} value={language}>{t(`videoVoice.language.${language}`)}</option>)}
            </select></label>
            <label className="ready-release-buffer-toggle"><input type="checkbox" checked={draft.generate_image}
              onChange={event => change('generate_image', event.target.checked)} />{t('readyBuffer.generateImage')}</label>
          </>}
        </> : <p>{t('readyBuffer.sourceUnavailable')}</p>}
        </>}
        <div className="inline-actions">
          <button type="submit" className="btn" disabled={!preparedDraft && !sourcesValid}>{t(state.enabled ? 'common.save' : 'readyBuffer.turnOn')}</button>
          <button type="button" className="btn btn-secondary" onClick={() => { setDraft(null); setError(null) }}>{t('common.cancel')}</button>
        </div>
      </fieldset>
    </form>}
  </section>
}
