import { Fragment, useEffect, useId, useState } from 'react'
import { customMcpSourcesUpdatedEvent, listCustomMcpSources } from '../adapters/customMcp'
import { useI18n } from '../i18n'
import './MaterialSelectionRules.css'

const builtInNames = {
  wikimedia_commons: 'Wikimedia Commons',
  the_met: 'The Metropolitan Museum of Art',
  cleveland_art: 'The Cleveland Museum of Art',
}
const bindingFields = new Set(['query', 'places', 'year_from', 'year_to', 'first_place', 'first_year', 'limit'])
const isMcp = (id) => typeof id === 'string' && id.startsWith('mcp:')
const providerIds = (source) => (Array.isArray(source?.providers) ? source.providers : [source?.provider]).filter(Boolean)

export const unavailableMaterialSourceCount = (source) =>
  Number.isInteger(source?.unavailable_mcp_sources) ? Math.max(0, source.unavailable_mcp_sources) : 0

export function hasScheduledMcp(source) {
  return providerIds(source).some(isMcp) || unavailableMaterialSourceCount(source) > 0
}

export default function MaterialScheduleSources({ source, labels, workspaceId, actorId }) {
  const { t } = useI18n()
  const titleId = useId()
  const providers = providerIds(source)
  const hasMcp = providers.some(isMcp)
  const [checked, setChecked] = useState(null)

  useEffect(() => {
    if (!workspaceId || !actorId || !hasMcp) return undefined
    let request
    function load() {
      request?.abort()
      const current = new AbortController()
      request = current
      setChecked(null)
      listCustomMcpSources(workspaceId, current.signal).then(result => {
        if (!current.signal.aborted) {
          const names = new Map((result?.items || []).map(item => [`mcp:${item.id}`, item.name]))
          setChecked({ workspaceId, actorId, names })
        }
      }).catch(() => {
        if (!current.signal.aborted) setChecked({ workspaceId, actorId, names: new Map() })
      })
    }
    function onUpdate(event) {
      if (event.detail?.workspaceId === workspaceId) load()
    }
    load()
    window.addEventListener('focus', load)
    window.addEventListener(customMcpSourcesUpdatedEvent, onUpdate)
    return () => {
      request?.abort()
      window.removeEventListener('focus', load)
      window.removeEventListener(customMcpSourcesUpdatedEvent, onUpdate)
    }
  }, [workspaceId, actorId, hasMcp])

  if (!source) return null
  const usableLabels = Array.isArray(labels) && labels.length === providers.length
  if (!hasScheduledMcp(source)) {
    const names = usableLabels ? labels : providers
    return names.length ? <p>{t('materialSelection.catalogue', { provider: names.join(' → ') })}</p> : null
  }

  const allowed = checked?.workspaceId === workspaceId && checked?.actorId === actorId ? checked.names : null
  const rows = providers.flatMap((id, index) => {
    if (!isMcp(id)) return [{ id, name: (usableLabels && labels[index]) || builtInNames[id] || id }]
    const descriptor = source.mcp_sources?.[id]
    return allowed?.get(id) && descriptor?.search ? [{ id, name: allowed.get(id), descriptor }] : []
  })
  const unavailable = unavailableMaterialSourceCount(source) + (allowed ? providers.length - rows.length : 0)

  return <section className="material-schedule-sources" aria-labelledby={titleId}>
    <h4 id={titleId}>{t('materialSelection.mcp.order')}</h4>
    {hasMcp && !allowed && <p className="muted" role="status">{t('materialSelection.mcp.checking')}</p>}
    {rows.length > 0 && <ol>
      {rows.map(({ id, name, descriptor }) => <li key={id}>
        <strong>{name}</strong>
        {descriptor && <dl className="muted">
          <dt>{t('materialSelection.mcp.search')}</dt><dd><code>{descriptor.search.tool}</code></dd>
          {descriptor.record?.tool && <>
            <dt>{t('materialSelection.mcp.record')}</dt><dd><code>{descriptor.record.tool}</code></dd>
          </>}
          {Object.entries(descriptor.search.bindings || {}).filter(([, field]) => bindingFields.has(field)).map(([argument, field]) =>
            <Fragment key={argument}>
              <dt>{t(`materialSelection.mcp.binding.${field}`)}</dt><dd><code>{argument}</code></dd>
            </Fragment>)}
        </dl>}
      </li>)}
    </ol>}
    {unavailable > 0 && <p role="status">{t('materialSelection.mcp.unavailable', { count: unavailable })}</p>}
    {source.first_queries?.length > 0 && <p>{t('materialSelection.mcp.firstQueries', { queries: source.first_queries.join(' · ') })}</p>}
  </section>
}
