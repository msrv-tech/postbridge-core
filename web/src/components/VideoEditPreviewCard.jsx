import { useRef, useState } from 'react'
import { Link } from 'react-router-dom'
import { useI18n } from '../i18n'
import './VideoEditPreviewCard.css'

const uuid = /^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$/i
const cardIdPattern = /^\d{1,18}$/
const effects = new Set(['none', 'monochrome', 'sepia', 'vignette'])
const versionNumber = value => Number.isSafeInteger(value) && value > 0
const duration = value => Number.isFinite(value) && value >= 0
const sceneSide = value => value === null || (Number.isSafeInteger(value?.position)
  && value.position > 0 && duration(value.duration_seconds))

export function isVideoEditPreviewCard(card) {
  return card?.kind === 'video_generation' && card.summary && Object.hasOwn(card.summary, 'preview')
}

function readPreview(card) {
  const preview = card.summary.preview
  if (preview?.schema_version !== 'video_scene_edit.v1'
    || !uuid.test(preview.project_id)
    || !versionNumber(preview.source_version)
    || (card.summary.version != null && card.summary.version !== preview.source_version)
    || !duration(preview.duration_seconds?.before) || !duration(preview.duration_seconds?.after)
    || !preview.changes?.length || !Array.isArray(preview.changes)
    || !preview.changes.every(change => typeof change?.scene_id === 'string' && change.scene_id
      && (change.before || change.after) && sceneSide(change.before) && sceneSide(change.after))
    || new Set(preview.changes.map(change => change.scene_id)).size !== preview.changes.length) return null
  return preview
}

function updatedVersion(preview, result) {
  if (result?.project_id === preview.project_id && versionNumber(result.version) && result.version > preview.source_version) {
    return result.version
  }
  return null
}

function attemptState(key) {
  try {
    const saved = sessionStorage.getItem(key)
    if (saved === 'submitted' || saved === 'conflict') return saved
  } catch { /* The mounted card still tracks its attempt. */ }
  return ''
}

function SceneSnapshot({ scene, label }) {
  const { t } = useI18n()
  return <div>
    <strong>{label}</strong>
    {scene ? <dl>
      <dt>{t('videoEditPreview.position')}</dt>
      <dd>{scene.position}</dd>
      <dt>{t('videoEditPreview.duration')}</dt>
      <dd>{t('videoEditPreview.seconds', { seconds: scene.duration_seconds })}</dd>
      <dt>{t('videoEditPreview.material')}</dt>
      <dd>{typeof scene.asset_id === 'string' && scene.asset_id ? scene.asset_id : t('videoEditPreview.empty')}</dd>
      <dt>{t('videoEditPreview.speech')}</dt>
      <dd>{typeof scene.narration_text === 'string' && scene.narration_text
        ? scene.narration_text
        : scene.speech_asset_id ? t('videoEditPreview.recordedSpeech') : t('videoEditPreview.empty')}</dd>
      <dt>{t('videoEditPreview.effect')}</dt>
      <dd>{effects.has(scene.effect) ? t(`videoStoryboard.effect.${scene.effect}`) : t('videoEditPreview.empty')}</dd>
      {scene.regenerate_image && <><dt>{t('videoEditPreview.image')}</dt><dd>{t('videoEditPreview.replaceIllustration')}</dd></>}
      {scene.regenerate_video && <><dt>{t('videoEditPreview.video')}</dt><dd>{t(scene.asset_id
        ? 'videoEditPreview.animateFrame' : 'videoEditPreview.generateClip')}</dd></>}
    </dl> : <p>{t('videoEditPreview.noScene')}</p>}
  </div>
}

export default function VideoEditPreviewCard({ workspaceId, actorId, scope, card, videoUpdate, disabled, onApply, onReadback }) {
  const { t } = useI18n()
  const cardId = String(card.id)
  const preview = readPreview(card)
  const storageKey = JSON.stringify(['postbridge.videoEditPreview', actorId, workspaceId, scope, cardId])
  const [attempt, setAttempt] = useState(() => attemptState(storageKey))
  const [confirmed, setConfirmed] = useState(null)
  const [busy, setBusy] = useState('')
  const [checkFailed, setCheckFailed] = useState(false)
  const inFlight = useRef(false)

  if (!preview || !workspaceId || !cardIdPattern.test(cardId)) {
    return <p role="status">{t('videoEditPreview.unavailable')}</p>
  }

  const resultVersion = updatedVersion(preview, confirmed?.video_update)
    || (card.status === 'applied' ? updatedVersion(preview, videoUpdate) : null)
  const applied = Boolean(resultVersion) || confirmed?.applied || card.status === 'applied'
  const conflict = !applied && attempt === 'conflict'
  const canApply = !applied && card.status === 'proposed' && !attempt && onApply
  const canCheck = !resultVersion && !conflict && (attempt === 'submitted' || applied) && onReadback
  const versionRoute = version => `/workspaces/${encodeURIComponent(workspaceId)}/content/videos/${preview.project_id}?version=${version}`

  function saveAttempt(state) {
    setAttempt(state)
    try { sessionStorage.setItem(storageKey, state) } catch { /* The mounted card still tracks its attempt. */ }
  }

  const apply = async () => {
    if (disabled || inFlight.current || !canApply) return
    const saved = attemptState(storageKey)
    if (saved) {
      setAttempt(saved)
      return
    }
    inFlight.current = true
    saveAttempt('submitted')
    setBusy('apply')
    try {
      const result = await onApply(cardId)
      if (updatedVersion(preview, result?.video_update)) setConfirmed({ applied: true, video_update: result.video_update })
    } catch (error) {
      if (error?.status === 409 && error.code === 'VIDEO_VERSION_CONFLICT') saveAttempt('conflict')
    } finally {
      inFlight.current = false
      setBusy('')
    }
  }

  const readback = async () => {
    if (disabled || inFlight.current || !canCheck) return
    inFlight.current = true
    setBusy('read')
    setCheckFailed(false)
    try {
      const result = await onReadback(cardId)
      if (String(result?.video_action?.id) === cardId && result.video_action.status === 'applied') {
        setConfirmed({ applied: true, video_update: result.video_update })
        setCheckFailed(!updatedVersion(preview, result.video_update))
      } else {
        setCheckFailed(true)
      }
    } catch {
      setCheckFailed(true)
    } finally {
      inFlight.current = false
      setBusy('')
    }
  }

  return <section className="video-edit-preview" aria-label={t('videoEditPreview.title')} aria-busy={Boolean(busy)}>
    <strong>{t('videoEditPreview.title')}</strong>
    <div>{typeof card.summary.brief === 'string' && card.summary.brief ? card.summary.brief : preview.project_id}</div>
    <Link to={versionRoute(preview.source_version)}>{t('videoEditPreview.selected', { version: preview.source_version })}</Link>
    <p>{t('videoEditPreview.total', { before: preview.duration_seconds.before, after: preview.duration_seconds.after })}</p>
    {preview.changes.map(change => <section key={change.scene_id} className="video-edit-preview-scene">
      <strong>{t('videoEditPreview.scene', { position: (change.after || change.before).position })}</strong>
      <div className="video-edit-preview-comparison">
        <SceneSnapshot scene={change.before} label={t('videoEditPreview.before')} />
        <SceneSnapshot scene={change.after} label={t('videoEditPreview.after')} />
      </div>
    </section>)}
    {canApply && <button className="btn" type="button" disabled={disabled || Boolean(busy)} onClick={apply}>{t('videoEditPreview.apply')}</button>}
    {busy && <p role="status">{t(busy === 'apply' ? 'videoEditPreview.applying' : 'common.loading')}</p>}
    {conflict && <p role="alert">{t('videoEditPreview.conflict')}</p>}
    {applied && <p role="status">{t('videoAssistant.applied')}{resultVersion && <> · <Link to={versionRoute(resultVersion)}>{t('videoEditPreview.openResult', { version: resultVersion })}</Link></>}</p>}
    {!busy && !applied && !conflict && attempt === 'submitted' && <p role="status">{t('videoEditPreview.uncertain')}</p>}
    {checkFailed && <p role="status">{t('videoEditPreview.noResult')}</p>}
    {canCheck && <button className="btn btn-secondary" type="button" disabled={disabled || Boolean(busy)} onClick={readback}>{t('videoEditPreview.check')}</button>}
  </section>
}
