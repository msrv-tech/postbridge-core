import VideoScheduleBranding from './VideoScheduleBranding'
import PlatformLogo from './PlatformLogo'
import MaterialSelectionRules from './MaterialSelectionRules'
import { retiredMaterialObjectRules } from '../materialSchedule'
import MaterialScheduleSources, { hasScheduledMcp, unavailableMaterialSourceCount } from './MaterialScheduleSources'
import { useEffect, useId, useMemo, useRef, useState } from 'react'
import { Link, useLocation, useNavigate } from 'react-router-dom'
import { askSupportAssistant, askGeneralSupport, applyAssistantVideoAction, readAssistantAction } from '../adapters/supportAssistant'
import {
  isSupportAssistantHidden,
  setSupportAssistantHidden,
  supportAssistantVisibilityEvent,
} from '../adapters/supportAssistantVisibility'
import { customMcpError, customMcpSourcesUpdatedEvent, listCustomMcpSources } from '../adapters/customMcp'
import { isSelfhostMode } from '../adapters/runtime'
import { useI18n } from '../i18n'
import { useAuth } from '../useAuth'
import VideoEditPreviewCard, { isVideoEditPreviewCard } from './VideoEditPreviewCard'
import { reachMetrikaGoal } from '../metrika'
import './CustomMcpSettings.css'

function assistantActionRoute(workspaceId, response) {
  if (isSafeWorkspaceRoute(workspaceId, response?.route)) return response.route
  const action = response?.next_action
  if (action === 'add_channel') return `/workspaces/${workspaceId}/channels`
  if (action === 'create_bridge') return `/workspaces/${workspaceId}/migrate`
  if (action === 'open_editor') return `/workspaces/${workspaceId}/content`
  if (action === 'open_import') return `/workspaces/${workspaceId}/channels`
  if (action === 'open_billing') return `/workspaces/${workspaceId}/settings?billing=change-plan`
  if (action === 'open_settings') return `/workspaces/${workspaceId}/settings`
  return ''
}

function isSafeWorkspaceRoute(workspaceId, route) {
  if (!workspaceId || typeof route !== 'string' || !route) return false
  if (route.startsWith('//') || /^[a-z][a-z0-9+.-]*:/i.test(route)) return false
  const prefix = `/workspaces/${workspaceId}`
  return route === prefix || route.startsWith(`${prefix}/`) || route.startsWith(`${prefix}?`)
}

function pageFromPath(pathname) {
  if (pathname.includes('/content/videos') || pathname.includes('/agents/videos') || pathname.includes('/content/video-campaigns')) return 'video'
  if (pathname.includes('/channels')) return 'channels'
  if (pathname.includes('/content')) return 'content'
  if (pathname.includes('/agents/')) return 'agents'
  if (pathname.includes('/settings')) return 'settings'
  return 'workspace'
}

function assistantActionLabel(t, action) {
  if (action === 'add_channel') return t('assistant.action.addChannel')
  if (action === 'create_bridge') return t('assistant.action.createBridge')
  if (action === 'open_video') return t('video.open')
  if (action === 'open_editor') return t('assistant.action.openEditor')
  if (action === 'open_import') return t('assistant.action.openImport')
  if (action === 'open_billing') return t('assistant.action.openBilling')
  if (action === 'open_settings') return t('assistant.action.openSettings')
  return t('assistant.openAction')
}

function positionKey(workspaceId) {
  return `postbridge_support_assistant_position_${workspaceId}`
}

function readPosition(workspaceId) {
  if (typeof window === 'undefined' || !workspaceId) return null
  try {
    const raw = window.localStorage.getItem(positionKey(workspaceId))
    const parsed = raw ? JSON.parse(raw) : null
    if (Number.isFinite(parsed?.x) && Number.isFinite(parsed?.y)) {
      return { x: parsed.x, y: parsed.y }
    }
  } catch {
    // keep default position
  }
  return null
}

function writePosition(workspaceId, position) {
  if (typeof window === 'undefined' || !workspaceId || !position) return
  window.localStorage.setItem(positionKey(workspaceId), JSON.stringify(position))
}

function clampPosition(position, node) {
  const width = node?.offsetWidth || 360
  const height = node?.offsetHeight || 220
  const margin = 12
  return {
    x: Math.max(margin, Math.min(position.x, window.innerWidth - width - margin)),
    y: Math.max(margin, Math.min(position.y, window.innerHeight - height - margin)),
  }
}

export default function SupportAssistantWidget({ workspaceId }) {
  const location = useLocation()
  const navigate = useNavigate()
  const { locale, t } = useI18n()
  const { user } = useAuth()
  const actorId = user?.user_id || user?.id
  const connectorPage = /\/connectors(?:\/|$)/.test(location.pathname)
  const widgetStorageId = workspaceId || 'general'
  const videoProjectId = location.pathname.match(/\/content\/videos\/([0-9a-f-]{36})$/i)?.[1] || ''
  const [mode, setMode] = useState(() => workspaceId && ['content', 'video', 'agents'].includes(pageFromPath(location.pathname)) ? 'generation' : 'support')
  const [queuedQuestion, setQueuedQuestion] = useState('')
  const [pendingCard, setPendingCard] = useState('')
  const contextKey = mode === 'support' ? `support/${locale}`
    : JSON.stringify([actorId, workspaceId, location.pathname, location.search, 'generation'])
  const contextRef = useRef(contextKey)
  contextRef.current = contextKey
  useEffect(() => {
    contextRef.current = contextKey
    return () => { contextRef.current = null }
  }, [contextKey])
  const widgetRef = useRef(null)
  const requestRef = useRef(null)
  const [hidden, setHidden] = useState(() => isSupportAssistantHidden(widgetStorageId))
  const [collapsed, setCollapsed] = useState(() => !workspaceId || connectorPage || location.pathname.includes('/videos') || location.pathname.includes('/content/video-campaigns'))
  const [position, setPosition] = useState(() => readPosition(widgetStorageId))
  const [drag, setDrag] = useState(null)
  const [question, setQuestion] = useState('')
  const [answer, setAnswer] = useState(null)
  const [loading, setLoading] = useState(false)
  const [error, setError] = useState('')
  const [conversationId, setConversationId] = useState('')
  const mcpSourceLabel = useId()
  const [mcpSelection, setMcpSelection] = useState(null)
  const [mcpSources, setMcpSources] = useState(null)
  const mayChooseMcp = Boolean(actorId && workspaceId && !isSelfhostMode() && !hidden && !collapsed && mode === 'generation')
  const sources = mcpSources?.context === contextKey ? mcpSources.items : []
  const selectedMcp = mcpSelection?.context === contextKey ? mcpSelection.item : null
  const selectedMcpMissing = Boolean(selectedMcp && !sources.some(source => source.id === selectedMcp.id))
  const page = useMemo(() => pageFromPath(location.pathname), [location.pathname])

  useEffect(() => {
    setHidden(isSupportAssistantHidden(widgetStorageId))
    setPosition(readPosition(widgetStorageId))
    setQuestion('')
    setAnswer(null)
    setError('')
    setConversationId('')
    setMcpSelection(null)
    setLoading(false)
    setCollapsed(!workspaceId || page === 'video' || connectorPage)
    requestRef.current = null
  }, [contextKey, connectorPage])

  useEffect(() => { if (!workspaceId) setMode('support') }, [workspaceId])

  useEffect(() => {
    const cardId = new URLSearchParams(location.search).get('assistant_card')
    if (isSelfhostMode() || !workspaceId || !cardId || !/^\d{1,18}$/.test(cardId)) {
      setPendingCard('')
      return
    }
    setMode('generation')
    setPendingCard(cardId)
  }, [workspaceId, location.pathname, location.search])

  useEffect(() => {
    if (!pendingCard || mode !== 'generation') return
    let active = true
    setHidden(false)
    setCollapsed(false)
    setLoading(true)
    readAssistantAction(workspaceId, pendingCard).then((response) => {
      if (!active) return
      setAnswer(response)
      setConversationId(response.conversation_id || '')
    }).catch((e) => {
      if (active) {
        setAnswer(null)
        setError(e.message)
      }
    })
      .finally(() => { if (active) { setLoading(false); setPendingCard('') } })
    return () => { active = false }
  }, [pendingCard, contextKey])

  useEffect(() => {
    const handleVisibility = (event) => {
      if (event.detail?.workspaceId && event.detail.workspaceId !== widgetStorageId) return
      setHidden(isSupportAssistantHidden(widgetStorageId))
    }
    const collapseForEditor = (event) => {
      if (event.detail?.workspaceId === workspaceId && event.detail?.route === location.pathname) setCollapsed(true)
    }
    window.addEventListener(supportAssistantVisibilityEvent, handleVisibility)
    window.addEventListener('postbridge-assistant-collapse', collapseForEditor)
    return () => {
      window.removeEventListener(supportAssistantVisibilityEvent, handleVisibility)
      window.removeEventListener('postbridge-assistant-collapse', collapseForEditor)
    }
  }, [widgetStorageId, location.pathname])

  useEffect(() => {
    if (!drag) return undefined
    const handlePointerMove = (event) => {
      const next = clampPosition(
        {
          x: drag.originX + event.clientX - drag.startX,
          y: drag.originY + event.clientY - drag.startY,
        },
        widgetRef.current,
      )
      setPosition(next)
    }
    const handlePointerUp = () => {
      setDrag(null)
      setPosition((current) => {
        if (current) writePosition(widgetStorageId, current)
        return current
      })
    }
    window.addEventListener('pointermove', handlePointerMove)
    window.addEventListener('pointerup', handlePointerUp)
    return () => {
      window.removeEventListener('pointermove', handlePointerMove)
      window.removeEventListener('pointerup', handlePointerUp)
    }
  }, [drag, widgetStorageId])

  useEffect(() => {
    if (!mayChooseMcp) return undefined
    let request
    function loadSources() {
      request?.abort()
      const current = new AbortController()
      request = current
      listCustomMcpSources(workspaceId, current.signal).then(result => {
        if (!current.signal.aborted) {
          setMcpSources({ context: contextKey, items: Array.isArray(result?.items) ? result.items : [] })
        }
      }).catch(() => {
        if (!current.signal.aborted) setMcpSources({ context: contextKey, items: [] })
      })
    }
    function onUpdate(event) {
      if (event.detail?.workspaceId === workspaceId) loadSources()
    }
    loadSources()
    window.addEventListener(customMcpSourcesUpdatedEvent, onUpdate)
    window.addEventListener('focus', loadSources)
    return () => {
      request?.abort()
      window.removeEventListener(customMcpSourcesUpdatedEvent, onUpdate)
      window.removeEventListener('focus', loadSources)
    }
  }, [workspaceId, contextKey, mayChooseMcp])

  const askAssistant = async (rawQuestion, sourceId = '') => {
    const text = String(rawQuestion || '').trim() || t('assistant.defaultQuestion')
    if (loading) return
    const requestContext = contextKey
    setCollapsed(false)
    setLoading(true)
    setError('')
    if (sourceId || answer?.source) setAnswer(null)
    try {
      const videoContext = { workspaceId, projectId: videoProjectId, hasUnsavedChanges: false }
      if (mode === 'generation' && !sourceId) {
        window.dispatchEvent(new CustomEvent('postbridge-video-draft-context', { detail: videoContext }))
      }
      const fingerprint = JSON.stringify({ text, contextKey, mode, sourceId,
        ...(mode === 'generation' && !sourceId ? { videoContext } : {}) })
      if (requestRef.current?.fingerprint !== fingerprint) requestRef.current = { fingerprint, key: crypto.randomUUID() }
      const response = mode === 'support' ? await askGeneralSupport({
        question: text, conversation_id: conversationId || undefined,
        request_key: requestRef.current.key, locale,
      }) : await askSupportAssistant(workspaceId, {
        purpose: 'generation',
        request_key: requestRef.current.key,
        page,
        question: text,
        ...(sourceId ? { source_connector_id: sourceId, client_context: { locale } } : {
          conversation_id: conversationId || undefined,
          client_context: {
            route: `${location.pathname}${location.search}`,
            locale,
            video_project_id: videoContext.projectId || undefined,
            video_has_unsaved_changes: videoContext.hasUnsavedChanges || undefined,
            video_selected_version: videoContext.selectedVersion || undefined,
            video_material_ids: videoContext.materialIds || undefined,
            video_draft_brief: videoContext.brief || undefined,
          },
        }),
      })
      if (contextRef.current !== requestContext) return
      requestRef.current = null
      setAnswer(response)
      if (!isVideoEditPreviewCard(response.video_action) && response.video_update?.project_id === videoProjectId) {
        window.dispatchEvent(new CustomEvent('postbridge-video-updated', { detail: { workspaceId, ...response.video_update } }))
      }
      if (!sourceId) setConversationId(response.conversation_id || conversationId)
      reachMetrikaGoal('support_assistant_answered', {
        ...(mode === 'generation' ? { workspace_id: workspaceId, page } : { page: 'support' }),
        next_action: response.next_action || 'none',
      })
    } catch (e) {
      if (contextRef.current === requestContext) {
        if (sourceId) {
          setError(customMcpError(t, e, 'chat'))
          window.dispatchEvent(new CustomEvent(customMcpSourcesUpdatedEvent, { detail: { workspaceId } }))
        } else {
          setError(e.message || t('assistant.failed'))
        }
      }
    } finally {
      if (contextRef.current === requestContext) setLoading(false)
    }
  }

  useEffect(() => {
    const handleAsk = (event) => {
      if (event.detail?.workspaceId !== workspaceId) return
      if (event.detail?.projectId && event.detail.projectId !== videoProjectId) return
      setSupportAssistantHidden(workspaceId, false)
      setHidden(false)
      setMcpSelection(null)
      setQuestion(event.detail.question || '')
      setMode('generation')
      setQueuedQuestion(event.detail.question || t('assistant.defaultQuestion'))
    }
    window.addEventListener('postbridge-assistant-ask', handleAsk)
    return () => window.removeEventListener('postbridge-assistant-ask', handleAsk)
  }, [workspaceId, location.pathname, location.search, locale, conversationId, loading])

  useEffect(() => {
    if (!queuedQuestion || mode !== 'generation' || loading) return
    setQueuedQuestion('')
    setQuestion(queuedQuestion)
    void askAssistant(queuedQuestion)
  }, [queuedQuestion, mode, contextKey, loading])

  const applyVideoCard = async () => {
    if (loading || !answer?.video_action || retiredMaterialCard) return
    const requestContext = contextKey
    setLoading(true); setError('')
    try {
      const result = await applyAssistantVideoAction(workspaceId, answer.video_action.id)
      if (contextRef.current !== requestContext) return
      setAnswer((old) => ({ ...old, content_result: result.content_result, video_action: { ...old.video_action, status: 'applied' } }))
      window.dispatchEvent(new CustomEvent('postbridge-video-schedules-updated', { detail: { workspaceId } }))
      if (result.video_update) window.dispatchEvent(new CustomEvent('postbridge-video-updated', { detail: { workspaceId, ...result.video_update } }))
      const { id, summary } = answer.video_action
      if (summary.material_schedule) {
        window.dispatchEvent(new CustomEvent('postbridge-agent-tasks-updated', { detail: { workspaceId } }))
      }
      if (!isSafeWorkspaceRoute(workspaceId, result.route)) return
      if (summary.material_schedule && summary.material_settings) {
        const route = new URL(result.route, window.location.origin)
        route.searchParams.set('assistant_card', id)
        if (route.pathname === location.pathname && route.search === location.search && route.hash === location.hash) {
          setPendingCard(String(id))
        } else {
          navigate(route.pathname + route.search + route.hash)
        }
      } else {
        navigate(result.route)
      }
    } catch (e) { if (contextRef.current === requestContext) setError(e.message) }
    finally { if (contextRef.current === requestContext) setLoading(false) }
  }

  const runVideoPreviewRequest = async (request, cardId) => {
    const requestContext = contextKey
    setLoading(true)
    setError('')
    try {
      return await request(workspaceId, cardId)
    } catch (failure) {
      if (contextRef.current === requestContext && [401, 403, 410].includes(failure?.status)) {
        setAnswer(null)
        setError(failure.message)
      }
      throw failure
    } finally {
      if (contextRef.current === requestContext) setLoading(false)
    }
  }

  const submitQuestion = (event) => {
    event.preventDefault()
    if (loading) return
    const sourceId = mode === 'generation' ? selectedMcp?.id : undefined
    if (sourceId && !question.trim()) return
    setMcpSelection(null)
    void askAssistant(question, sourceId)
  }

  const videoEditPreview = isVideoEditPreviewCard(answer?.video_action)
  const materialSummary = answer?.video_action?.summary
  const materialSettings = materialSummary?.material_settings
  const materialRules = materialSummary?.effective_material_rules || materialSettings?.rules
  const retiredMaterialCard = materialSummary?.material_schedule && retiredMaterialObjectRules(materialRules)
  const scheduledMcp = materialSummary?.material_schedule && hasScheduledMcp(materialSettings)
  const materialCardId = scheduledMcp ? answer.video_action.id : null

  useEffect(() => {
    if (!materialCardId || loading || hidden || collapsed) return undefined
    const refresh = () => setPendingCard(String(materialCardId))
    const afterUpdate = (event) => {
      if (event.detail?.workspaceId === workspaceId) refresh()
    }
    window.addEventListener('focus', refresh)
    window.addEventListener(customMcpSourcesUpdatedEvent, afterUpdate)
    return () => {
      window.removeEventListener('focus', refresh)
      window.removeEventListener(customMcpSourcesUpdatedEvent, afterUpdate)
    }
  }, [materialCardId, workspaceId, contextKey, loading, hidden, collapsed])
  const actionRoute = videoEditPreview ? '' : assistantActionRoute(workspaceId, answer)
  const widgetStyle = position ? { left: `${position.x}px`, top: `${position.y}px`, right: 'auto', bottom: 'auto' } : undefined
  const startDrag = (event) => {
    const target = event.target instanceof Element ? event.target : null
    if (event.button !== 0 || target?.closest('button, a, input')) return
    const rect = widgetRef.current?.getBoundingClientRect()
    if (!rect) return
    setDrag({
      startX: event.clientX,
      startY: event.clientY,
      originX: rect.left,
      originY: rect.top,
    })
  }

  if (isSelfhostMode() || hidden) return null

  if (collapsed) {
    return (
      <div ref={widgetRef} className="support-assistant-widget is-collapsed" style={widgetStyle}>
        <button
          type="button"
          className="support-assistant-launcher"
          onClick={() => setCollapsed(false)}
          aria-label={t('assistant.expand')}
        >
          <span className="support-assistant-launcher-badge">{t('assistant.badgeShort')}</span>
          <span>{t('assistant.title')}</span>
        </button>
      </div>
    )
  }

  return (
    <aside ref={widgetRef} className="support-assistant-widget" style={widgetStyle} aria-label={t('assistant.title')}>
      <div className="support-assistant-window">
        <div className="support-assistant-header" onPointerDown={startDrag}>
          <div>
            <span className="badge badge-running">{t('assistant.badge')}</span>
            <h3>{t('assistant.title')}</h3>
          </div>
          <div className="support-assistant-controls">
            <button
              type="button"
              className="support-assistant-icon-button"
              onClick={() => setCollapsed(true)}
              aria-label={t('assistant.collapse')}
              title={t('assistant.collapse')}
            >
              -
            </button>
            <button
              type="button"
              className="support-assistant-icon-button"
              onClick={() => setSupportAssistantHidden(widgetStorageId, true)}
              aria-label={t('assistant.hide')}
              title={t('assistant.hide')}
            >
              x
            </button>
          </div>
        </div>
        <div className="support-assistant-body">
          <div className="inline-actions" role="group" aria-label={t('assistant.mode.label')}>
            <button type="button" className={`btn btn-small${mode === 'support' ? '' : ' btn-secondary'}`} aria-pressed={mode === 'support'} disabled={loading} onClick={() => setMode('support')}>{t('assistant.mode.support')}</button>
            {workspaceId && <button type="button" className={`btn btn-small${mode === 'generation' ? '' : ' btn-secondary'}`} aria-pressed={mode === 'generation'} disabled={loading} onClick={() => setMode('generation')}>{t('assistant.mode.generation')}</button>}
          </div>
          {scheduledMcp ? null : answer?.message ? (
            <>
              <p className="support-assistant-answer">{answer.message}</p>
              {answer.source?.name && answer.source?.domain && <p className="muted assistant-custom-mcp-source">
                {t('customMcp.source.used', { name: answer.source.name, domain: answer.source.domain })}
              </p>}
            </>
          ) : (
            <p className="section-copy">{t('assistant.empty')}</p>
          )}
          {!videoEditPreview && answer?.video_update && answer.video_update.project_id !== videoProjectId && <Link className="btn btn-secondary" to={`/workspaces/${workspaceId}/content/videos/${answer.video_update.project_id}`}>{t('video.open')}</Link>}
          {videoEditPreview ? <div className="support-assistant-video-card">
            <VideoEditPreviewCard key={JSON.stringify([actorId, contextKey, answer.video_action.id])}
              workspaceId={workspaceId} actorId={actorId} scope="assistant"
              card={answer.video_action} videoUpdate={answer.video_update} disabled={loading}
              onApply={id => runVideoPreviewRequest(applyAssistantVideoAction, id)}
              onReadback={id => runVideoPreviewRequest(readAssistantAction, id)} />
          </div> : answer?.video_action && <div className="support-assistant-video-card">
            <strong>{t(answer.video_action.summary.material_schedule ? "materialSelection.schedule" : `videoAssistant.card.${answer.video_action.kind}`)}</strong>
            <p>{answer.video_action.summary.brief}</p>
            {answer.video_action.summary.version && <p>{t('video.version', { version: answer.video_action.summary.version })}</p>}
            {answer.video_action.summary.material_schedule ? <>
              <p>{answer.video_action.summary.schedule_cron ? `${answer.video_action.summary.schedule_cron} · ${answer.video_action.summary.timezone}` : t('materialSelection.once')}</p>
              {materialSettings && <>
                <MaterialScheduleSources source={materialSettings} labels={materialSummary.material_providers}
                  workspaceId={workspaceId} actorId={actorId} />
                <p>{[...(materialSettings.queries || []), ...(materialSettings.places || [])].join(' · ')}</p>
                {!retiredMaterialObjectRules(materialRules) &&
                  (materialSettings.year_from > 1 || materialSettings.year_to < 9999) &&
                  <p>{materialSettings.year_from}–{materialSettings.year_to}</p>}
                {materialSettings.first_topic && <p>{materialSettings.first_topic}</p>}
                <MaterialSelectionRules rules={materialRules} source={materialSettings} />
              </>}
              {answer.video_action.summary.material_source && <p>{t('materialSelection.source', { source: answer.video_action.summary.material_source })} · {t(`videoVoice.language.${answer.video_action.summary.language}`)}</p>}
              {answer.video_action.summary.material_source && <p>{t('videoSchedule.draftOnly')}</p>}
              {materialSummary.editorial_instructions && (
                <p>{t('topicScout.task.instructions', { instructions: materialSummary.editorial_instructions })}</p>
              )}
              {answer.video_action.summary.material_edit && <p>{t('videoSchedule.agentStatusKept')}</p>}
            </> : ['schedule', 'schedule_edit'].includes(answer.video_action.kind) ? <>
              <p>{answer.video_action.summary.frequency === 'custom' ? answer.video_action.summary.schedule_cron : `${t(`topicScout.schedule.${answer.video_action.summary.frequency}`)} · ${answer.video_action.summary.time}`} · {answer.video_action.summary.timezone}</p>
              {answer.video_action.summary.production_lead_minutes && <p>{t('videoSchedule.lead', { minutes: answer.video_action.summary.production_lead_minutes })}</p>}
              {answer.video_action.summary.frequency === 'weekly' && <p>{t(`weekday.${['sunday', 'monday', 'tuesday', 'wednesday', 'thursday', 'friday', 'saturday'][answer.video_action.summary.weekday % 7]}`)}</p>}
              <p>{t(`videoAssistant.mode.${answer.video_action.summary.mode || 'autopilot'}`)}</p>
              {answer.video_action.summary.generated_visuals && <p>{t(`videoGeneration.${answer.video_action.summary.generated_visuals}`)}</p>}
              <p>{t('videoSchedule.agentOutput', { count: answer.video_action.summary.count || 1, language: t(`videoVoice.language.${answer.video_action.summary.language || 'ru'}`) })}</p>
              {answer.video_action.summary.variants?.map((v, i) => <p key={i}>{[t(`videoVoice.language.${v.language}`), v.voice, v.voice_style && t(`videoVoice.style.${v.voice_style}`)].filter(Boolean).join(' · ')}</p>)}
              {answer.video_action.summary.voice && <p>{answer.video_action.summary.voice} · {answer.video_action.summary.duration_seconds} s</p>}
              <VideoScheduleBranding copy={answer.video_action.summary.publication_copy}
                outro={answer.video_action.summary.outro} sceneCount={answer.video_action.summary.storyboard_scene_count} />
              {answer.video_action.summary.material_source && <p>{t('materialSelection.source', { source: answer.video_action.summary.material_source })}</p>}
              {answer.video_action.summary.material_folder != null && <p>{t('videoSchedule.agentFolder', { folder: answer.video_action.summary.material_folder || t('videoLibrary.noFolder'), count: answer.video_action.summary.material_limit })}</p>}
              {answer.video_action.summary.destinations?.length ? <>
                <p>{t('videoAuto.consent', { count: (answer.video_action.summary.count || 1) * (1 + (answer.video_action.summary.variants?.length || 0)) })}</p>
                {answer.video_action.summary.destinations.map((d, i) => <p key={i}>{d.title}{d.languages?.length ? ` · ${d.languages.join(', ')}` : ''}</p>)}
                <p>{answer.video_action.summary.caption}</p>
              </> : <p>{t('videoSchedule.draftOnly')}</p>}
              {answer.video_action.kind === 'schedule_edit' && <p>{t('videoSchedule.agentStatusKept')}</p>}
            </> : answer.video_action.kind === 'schedule_control' ? <p>{t(`videoAssistant.control.${answer.video_action.summary.action}`)} · {answer.video_action.summary.timezone}</p>
              : answer.video_action.kind === 'video_batch' ? <>
                <p>{t('videoSchedule.agentOutput', { count: answer.video_action.summary.count, language: '' })}</p>
                {answer.video_action.summary.variants?.map((v, i) => <p key={i}>{[t(`videoVoice.language.${v.language}`), v.voice, v.voice_style && t(`videoVoice.style.${v.voice_style}`)].filter(Boolean).join(' · ')}</p>)}
              </> : answer.video_action.kind === 'video_delivery' ? <>
                <p>{t(`videoAssistant.delivery.${answer.video_action.summary.action}`)}</p>
                {answer.video_action.summary.output_url && <details><summary>{t("video.preview")}</summary><video src={answer.video_action.summary.output_url} controls preload="none" style={{ maxHeight: 240, maxWidth: '100%' }} /></details>}
                {answer.video_action.summary.destinations?.map((d, i) => <p key={i}><PlatformLogo platform={d.platform} compact />{d.title} · {d.platform}</p>)}
                <p>{answer.video_action.summary.publish_at ? `${new Intl.DateTimeFormat(locale, { dateStyle: 'medium', timeStyle: 'short', timeZone: answer.video_action.summary.timezone }).format(new Date(answer.video_action.summary.publish_at))} · ${answer.video_action.summary.timezone}` : t('videoPublish.immediate')}</p>
                {answer.video_action.summary.tiktok?.map((choice, i) => <p key={i}>TikTok · {t(`tiktok.privacy.${choice.options.privacy_level}`)} · {['comment', 'duet', 'stitch'].map(key => `${t(`tiktok.allow.${key}`)}: ${choice.options[`allow_${key}`] ? t('common.yes') : t('common.no')}`).join(' · ')}<br />{[['commercial_content', 'commercial'], ['brand_organic', 'ownBrand'], ['branded_content', 'branded']].map(([key, label]) => `${t(`tiktok.${label}`)}: ${choice.options[key] ? t('common.yes') : t('common.no')}`).join(' · ')}<br />{t('tiktok.original')}<br /><a href="https://www.tiktok.com/legal/page/global/music-usage-confirmation/en" target="_blank" rel="noreferrer">{t('tiktok.musicConfirmation')}</a></p>)}
              </> : answer.video_action.kind === 'material_edit' ? <p>{answer.video_action.summary.previous_name} → {answer.video_action.summary.brief} · {answer.video_action.summary.previous_folder || '/'} → {answer.video_action.summary.folder || '/'}</p>
              : ['batch_cancel', 'video_cancel'].includes(answer.video_action.kind) ? <>{answer.video_action.kind === 'batch_cancel' && <p>{t('videoAssistant.cancelBatch', { count: answer.video_action.summary.count || 0, completed: answer.video_action.summary.completed || 0 })}</p>}<p>{t('videoAssistant.cancelHint')}</p></>
              : ['video_generation', 'content_generation'].includes(answer.video_action.kind) ? <>
                {answer.video_action.summary.task && <p>{t(`assistant.content.${answer.video_action.summary.task}`)}</p>}
                {answer.video_action.summary.operation && <p>{t(`assistant.video.${answer.video_action.summary.operation}`)}</p>}
                <p>{t('assistant.content.language')}: {answer.video_action.summary.language}</p>
                {answer.video_action.summary.voice && <p>{answer.video_action.summary.voice}</p>}
                {answer.video_action.summary.scenes?.length > 0 && <details><summary>{t('assistant.video.scenes')}</summary>
                  {answer.video_action.summary.scenes.map((scene, index) => <p key={scene.scene_id || index} className="assistant-content-result">
                    {index + 1}. {scene.caption}{scene.image_prompt ? `\n${scene.image_prompt}` : ''}{scene.narration_text ? `\n${scene.narration_text}` : ''}{scene.effect ? `\n${t('videoStoryboard.effect')} · ${t(`videoStoryboard.effect.${scene.effect}`)}` : ''}
                  </p>)}
                </details>}
                {answer.video_action.summary.source && <details><summary>{t('assistant.content.source')}</summary><p className="assistant-content-result">{answer.video_action.summary.source}</p></details>}
                {answer.video_action.summary.materials?.map((item, index) => <figure key={index}>
                  <img src={item.url} alt={item.name} loading="lazy" style={{ maxWidth: '100%', maxHeight: 180, borderRadius: 8 }} />
                  <figcaption>{item.name}</figcaption>
                </figure>)}
              </> : <><p>{answer.video_action.summary.caption}</p><p>{t('videoAssistant.draftHint')}</p></>}
            {retiredMaterialCard && answer.video_action.status !== 'applied' &&
              <p role="status">{t('materialSelection.retiredObject')}</p>}
            <button type="button" className="btn" disabled={loading || retiredMaterialCard || answer.video_action.status === 'applied' || unavailableMaterialSourceCount(materialSettings) > 0}
              onClick={applyVideoCard}>{t(answer.video_action.status === 'applied' ? 'videoAssistant.applied' : `videoAssistant.apply.${answer.video_action.kind}`)}</button>
          </div>}
          {answer?.content_result && <div className="assistant-content-result" aria-live="polite">
            <p>{answer.content_result.text}</p>
          </div>}
          {error && <p className="error" role="alert">{error}</p>}
        </div>
        <form className="support-assistant-form" onSubmit={submitQuestion}>
          {mayChooseMcp && (sources.length > 0 || selectedMcp) && <label className="assistant-custom-mcp-source">
            <span id={mcpSourceLabel}>{t('customMcp.source.label')}</span>
            <select aria-labelledby={mcpSourceLabel} value={selectedMcp?.id || ''} disabled={loading} onChange={(event) => {
              const item = sources.find(source => source.id === event.target.value)
              setMcpSelection(item ? { context: contextKey, item } : null)
            }}>
              <option value="">{t('customMcp.source.default')}</option>
              {selectedMcpMissing && <option value={selectedMcp.id}>
                {t('customMcp.source.unavailable', { name: selectedMcp.name, domain: selectedMcp.domain })}
              </option>}
              {sources.map(source => <option key={source.id} value={source.id}>
                {t('customMcp.source.option', { name: source.name, domain: source.domain })}
              </option>)}
            </select>
          </label>}
          <input
            type="text"
            value={question}
            onChange={(event) => setQuestion(event.target.value)}
            placeholder={t('assistant.placeholder')}
            aria-label={t('assistant.questionLabel')}
            disabled={loading}
            maxLength={mode === 'support' ? 2000 : 8000}
          />
          <div className="inline-actions support-assistant-actions">
            <button
              type="button"
              className="btn btn-secondary btn-small"
              onClick={() => {
                setMcpSelection(null)
                void askAssistant(t('assistant.defaultQuestion'))
              }}
              disabled={loading}
            >
              {t('assistant.defaultAction')}
            </button>
            <button type="submit" className="btn btn-small" disabled={loading || Boolean(selectedMcp && !question.trim())}>
              {loading ? t('assistant.loading') : t('assistant.ask')}
            </button>
            {actionRoute && answer?.next_action !== 'no_action' && (
              <Link to={actionRoute} className="btn btn-secondary btn-small">
                {assistantActionLabel(t, answer.next_action)}
              </Link>
            )}
          </div>
        </form>
      </div>
    </aside>
  )
}
