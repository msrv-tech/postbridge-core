import { useEffect, useId, useRef, useState } from 'react'
import {
  approveCustomMcpTools, createCustomMcpConnector, customMcpError, customMcpSourcesUpdatedEvent, disableCustomMcpConnector,
  discoverCustomMcpTools, getCustomMcpSettings, removeCustomMcpConnector, updateCustomMcpConnector,
} from '../adapters/customMcp'
import { useI18n } from '../i18n'
import './CustomMcpSettings.css'

const statuses = new Set(['needs_discovery', 'disabled', 'enabled', 'needs_review'])

function ConnectorForm({ connector, onSubmit, onCancel, disabled }) {
  const { t } = useI18n()
  const [authentication, setAuthentication] = useState(connector?.has_bearer_token ? 'keep' : 'none')
  const authLabel = useId()
  const tokenInput = useRef(null)

  function submit(event) {
    event.preventDefault()
    const fields = new FormData(event.currentTarget)
    const data = { name: fields.get('name').trim(), url: fields.get('url').trim() }
    if (!data.name || !data.url) return
    if (authentication === 'bearer') {
      data.bearer_token = tokenInput.current.value.trim()
      if (!data.bearer_token) {
        tokenInput.current.setCustomValidity(t('customMcp.tokenRequired'))
        tokenInput.current.reportValidity()
        return
      }
      tokenInput.current.value = ''
    } else if (authentication === 'none' && (!connector || connector.has_bearer_token)) {
      data.bearer_token = null
    }
    onSubmit(data)
  }

  return <form className="custom-mcp-form" onSubmit={submit}>
    <fieldset disabled={disabled}>
      <label>{t('customMcp.name')}<input name="name" required maxLength={100} defaultValue={connector?.name} /></label>
      <label>{t('customMcp.url')}<input name="url" type="url" required pattern="https://.+"
        maxLength={2048} defaultValue={connector?.url} /></label>
      <label><span id={authLabel}>{t('customMcp.authentication')}</span>
        <select aria-labelledby={authLabel} value={authentication} onChange={(event) => setAuthentication(event.target.value)}>
          {connector?.has_bearer_token && <option value="keep">{t('customMcp.auth.keep')}</option>}
          <option value="none">{t('customMcp.auth.none')}</option>
          <option value="bearer">{t('customMcp.auth.bearer')}</option>
        </select>
      </label>
      {authentication === 'bearer' && <label>{t('customMcp.token')}
        <input ref={tokenInput} type="password" autoComplete="new-password" maxLength={2056} required
          onInput={event => event.currentTarget.setCustomValidity('')} />
      </label>}
      {connector && <p className="muted">{t('customMcp.credentialsChanged')}</p>}
      <div className="inline-actions">
        <button className="btn btn-small" type="submit">{connector ? t('common.save') : t('customMcp.saveConnection')}</button>
        <button className="btn btn-secondary btn-small" type="button" onClick={onCancel}>{t('common.cancel')}</button>
      </div>
    </fieldset>
  </form>
}

function ToolReview({ connector, disabled, onApprove }) {
  const { t } = useI18n()
  const tools = connector.tools || []
  const [selected, setSelected] = useState(() => new Set(tools.filter(tool => tool.approved).map(tool => tool.name)))
  const audienceLabel = useId()
  const profileLabel = useId()
  const [profileDraft, setProfileDraft] = useState(null)
  const [profileError, setProfileError] = useState(false)
  const savedProfile = connector.material_profile ? JSON.stringify(connector.material_profile, null, 2) : ''
  const [audience, setAudience] = useState(connector.audience === 'workspace' ? 'workspace' : 'managers')
  const [confirmed, setConfirmed] = useState(false)
  const isEligible = tool => tool.eligible === true && Boolean(tool.fingerprint)
  const allowed = tools.filter(tool => isEligible(tool) && selected.has(tool.name))

  return <form className="custom-mcp-form" onSubmit={event => {
    event.preventDefault()
    if (disabled || !confirmed || !allowed.length) return
    let materialProfile
    if (profileDraft !== null && profileDraft !== savedProfile) {
      try {
        materialProfile = profileDraft.trim() ? JSON.parse(profileDraft) : null
        if (materialProfile !== null && (Array.isArray(materialProfile) || typeof materialProfile !== 'object')) throw new Error()
      } catch {
        setProfileError(true)
        return
      }
    }
    onApprove(audience, allowed.map(({ name, fingerprint }) => ({ name, fingerprint })), materialProfile)
  }}>
    <fieldset disabled={disabled}>
      <legend>{t('customMcp.tools')}</legend>
      <ul className="custom-mcp-tools">
        {tools.map(tool => <li key={tool.name}>
          <label>
            <input type="checkbox" checked={isEligible(tool) && selected.has(tool.name)} disabled={!isEligible(tool)}
              onChange={event => {
                const next = new Set(selected)
                if (event.target.checked) next.add(tool.name)
                else next.delete(tool.name)
                setSelected(next)
                setConfirmed(false)
              }} />
            <strong>{tool.name}</strong>
          </label>
          {!isEligible(tool) && <p className="muted">{t('customMcp.tool.ineligible')}</p>}
          {tool.description && <p>{tool.description}</p>}
          {tool.input_schema && <details>
            <summary>{t('customMcp.parameters')}</summary>
            <pre>{JSON.stringify(tool.input_schema, null, 2)}</pre>
          </details>}
        </li>)}
      </ul>
      <label><span id={audienceLabel}>{t('customMcp.audience')}</span>
        <select aria-labelledby={audienceLabel} value={audience} onChange={event => { setAudience(event.target.value); setConfirmed(false) }}>
          <option value="managers">{t('customMcp.audience.managers')}</option>
          <option value="workspace">{t('customMcp.audience.workspace')}</option>
        </select>
      </label>
      <details>
        <summary>{t('materialSelection.mcp.profile')}</summary>
        <p className="muted">{t('materialSelection.mcp.profileHint')}</p>
        <label><span id={profileLabel}>{t('materialSelection.mcp.profileJson')}</span>
          <textarea aria-labelledby={profileLabel} rows={7} spellCheck={false} value={profileDraft ?? savedProfile}
            onChange={event => {
              setProfileDraft(event.target.value)
              setProfileError(false)
              setConfirmed(false)
            }} />
        </label>
        {profileError && <p role="alert">{t('materialSelection.mcp.profileInvalid')}</p>}
      </details>
      <label className="custom-mcp-confirm">
        <input type="checkbox" checked={confirmed} onChange={event => setConfirmed(event.target.checked)} />
        <span>{t('customMcp.confirmReadOnly')}</span>
      </label>
      <button className="btn btn-small" type="submit" disabled={!confirmed || !allowed.length}>{t('customMcp.enable')}</button>
    </fieldset>
  </form>
}

export default function CustomMcpSettings({ workspaceId }) {
  const { t } = useI18n()
  const titleId = useId()
  const [snapshot, setSnapshot] = useState(null)
  const [unavailable, setUnavailable] = useState(false)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState(null)
  const [feedback, setFeedback] = useState('')
  const [editor, setEditor] = useState(null)
  const [review, setReview] = useState(null)
  const [removal, setRemoval] = useState(null)
  const scopeRequest = useRef(0)
  const mutating = useRef(false)

  async function refresh(signal) {
    const version = ++scopeRequest.current
    try {
      const current = await getCustomMcpSettings(workspaceId, signal)
      if (!signal?.aborted && version === scopeRequest.current) {
        setSnapshot(typeof current?.paid_access === 'boolean' && typeof current.can_manage === 'boolean'
          ? current : null)
        setUnavailable(false)
      }
    } catch (failure) {
      if (signal?.aborted || version !== scopeRequest.current) return
      setSnapshot(null)
      if (failure.status === 404) setUnavailable(true)
      else setError(failure)
    }
  }

  useEffect(() => {
    const controller = new AbortController()
    const sync = () => { void refresh(controller.signal) }
    sync()
    window.addEventListener('focus', sync)
    return () => {
      controller.abort()
      ++scopeRequest.current
      window.removeEventListener('focus', sync)
    }
  }, [workspaceId])

  async function change(action, status, complete) {
    if (mutating.current) return
    mutating.current = true
    setBusy(true)
    setError(null)
    setFeedback('')
    try {
      const result = await action()
      complete?.(result)
      setFeedback(status)
    } catch (failure) {
      setError(failure)
    } finally {
      await refresh()
      window.dispatchEvent(new CustomEvent(customMcpSourcesUpdatedEvent, { detail: { workspaceId } }))
      setBusy(false)
      mutating.current = false
    }
  }

  if (unavailable || (!snapshot && !error)) return null
  const canManage = snapshot?.can_manage === true
  const canConnect = canManage && snapshot?.paid_access === true

  return <section className="connector-detail-section custom-mcp-settings" aria-labelledby={titleId}>
    <h2 id={titleId}>{t('customMcp.title')}</h2>
    {snapshot?.paid_access === false && <p role="status">{t('customMcp.error.paid')}</p>}
    {snapshot?.paid_access === true && !canManage && <p>{t('customMcp.managedByAdmin')}</p>}
    {error && <p role="alert">{customMcpError(t, error)}</p>}
    {feedback && !error && <p role="status">{t(feedback)}</p>}
    {!snapshot && error && <button className="btn btn-secondary btn-small" type="button"
      onClick={() => { setError(null); void refresh() }}>{t('common.retry')}</button>}
    {canConnect && editor !== 'new' && <button type="button" className="btn btn-small" disabled={busy}
      onClick={() => { setEditor('new'); setReview(null) }}>{t('customMcp.add')}</button>}
    {canConnect && editor === 'new' && <ConnectorForm disabled={busy} onCancel={() => setEditor(null)}
      onSubmit={data => void change(() => createCustomMcpConnector(workspaceId, data), 'customMcp.saved',
        () => setEditor(null))} />}
    {canManage && (snapshot.connectors || []).map(connector => <article className="card custom-mcp-connection" key={connector.id}>
      <h3>{connector.name}</h3>
      <p className="muted">{connector.domain} · {statuses.has(connector.status)
        ? t(`customMcp.status.${connector.status}`) : t('customMcp.status.unknown')}</p>
      {connector.status === 'enabled' && <p className="muted">{t(connector.audience === 'workspace'
        ? 'customMcp.audience.workspace' : 'customMcp.audience.managers')}</p>}
      <div className="inline-actions">
        {canConnect && <button className="btn btn-secondary btn-small" type="button" disabled={busy}
          onClick={() => void change(() => discoverCustomMcpTools(workspaceId, connector), 'customMcp.checked',
            () => setReview(connector.id))}>{t('customMcp.check')}</button>}
        {canConnect && connector.tools?.length > 0 && <button className="btn btn-secondary btn-small" type="button"
          disabled={busy} onClick={() => setReview(review === connector.id ? null : connector.id)}>{t('customMcp.review')}</button>}
        {canConnect && <button className="btn btn-secondary btn-small" type="button" disabled={busy}
          onClick={() => setEditor(editor === connector.id ? null : connector.id)}>{t('common.edit')}</button>}
        {['enabled', 'needs_review'].includes(connector.status) && <button className="btn btn-secondary btn-small"
          type="button" disabled={busy} onClick={() => void change(() => disableCustomMcpConnector(workspaceId, connector),
            'customMcp.disabled', () => setReview(null))}>{t('customMcp.disable')}</button>}
        <button className="btn btn-secondary btn-small" type="button" disabled={busy}
          onClick={() => setRemoval(connector.id)}>{t('common.delete')}</button>
      </div>
      {canConnect && editor === connector.id && <ConnectorForm key={connector.revision} connector={connector}
        disabled={busy} onCancel={() => setEditor(null)} onSubmit={data => void change(
          () => updateCustomMcpConnector(workspaceId, connector.id, { ...data, revision: connector.revision }),
          'customMcp.saved', () => { setEditor(null); setReview(null) },
        )} />}
      {canConnect && review === connector.id && (connector.tools?.length
        ? <ToolReview key={connector.revision} connector={connector} disabled={busy} onApprove={(audience, tools, profile) =>
          void change(() => approveCustomMcpTools(workspaceId, connector, audience, tools, profile), 'customMcp.approved',
            () => setReview(null))} />
        : <p role="status">{t('customMcp.noTools')}</p>)}
      {removal === connector.id && <div className="custom-mcp-remove">
        <p>{t('customMcp.removeConfirmation', { name: connector.name })}</p>
        <div className="inline-actions">
          <button className="btn btn-small" type="button" disabled={busy} onClick={() =>
            void change(() => removeCustomMcpConnector(workspaceId, connector), 'customMcp.removed',
              () => setRemoval(null))}>{t('customMcp.remove')}</button>
          <button className="btn btn-secondary btn-small" type="button" disabled={busy}
            onClick={() => setRemoval(null)}>{t('common.cancel')}</button>
        </div>
      </div>}
    </article>)}
  </section>
}
