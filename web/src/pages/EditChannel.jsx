import PlatformLogo from '../components/PlatformLogo'
import { useState, useEffect, useRef } from 'react'
import { Link, useParams, useNavigate, useLocation } from 'react-router-dom'
import { getChannelRegistryItem, isChannelPlatformEnabled, isMetaChannelPlatform, updateChannelRegistryItem } from '../adapters/channels'
import { isSelfhostMode } from '../adapters/runtime'
import AppShell from '../components/AppShell'
import { useWorkspaceSwitchGuard } from '../components/WorkspaceNavigation'
import { useI18n } from '../i18n'
import { useAuth } from '../useAuth'

function platformLabel(platform) {
  const labels = {
    telegram: 'Telegram',
    max: 'MAX',
    vk: 'VK',
    zen: 'RSS',
    rss: 'RSS',
    postbridge: 'Postbridge',
    facebook: 'Facebook',
    instagram: 'Instagram',
  }
  return labels[platform] || platform
}

const metaRegistryStatuses = new Set(['active', 'pending', 'revoked', 'error'])

function MetaChannelDetails({ channel, allowChanges, addChannelPath }) {
  const { t } = useI18n()
  const status = metaRegistryStatuses.has(channel.status) ? channel.status : 'unknown'
  return (
    <section className="card" aria-label={t('editChannel.meta.title')} style={{ marginBottom: '1rem' }}>
      <h2>{t('editChannel.meta.title')}</h2>
      <dl>
        <dt>{t('metaConnections.assetId')}</dt>
        <dd style={{ marginLeft: 0, overflowWrap: 'anywhere' }}>{channel.platform_channel_id}</dd>
        <dt>{t('editChannel.meta.registryStatus')}</dt>
        <dd style={{ marginLeft: 0 }}>{t(`editChannel.meta.status.${status}`)}</dd>
      </dl>
      <p className="muted">{t(allowChanges ? 'editChannel.meta.unverified' : 'editChannel.meta.disabled')}</p>
      {allowChanges && <Link className="btn btn-secondary btn-small" to={addChannelPath}>{t('addChannel.title')}</Link>}
    </section>
  )
}

export default function EditChannel() {
  const { workspaceId, channelId } = useParams()
  const { user } = useAuth()
  const actorId = user?.user_id || user?.id || ''
  return <ChannelEditor key={JSON.stringify([workspaceId, channelId, actorId])}
    workspaceId={workspaceId} channelId={channelId} actorId={actorId} />
}

function ChannelEditor({ workspaceId, channelId, actorId }) {
  const { t } = useI18n()
  const navigate = useNavigate()
  const location = useLocation()
  const request = useRef(null)
  const [channel, setChannel] = useState(null)
  const [title, setTitle] = useState('')
  const [canRead, setCanRead] = useState(false)
  const [canWrite, setCanWrite] = useState(false)
  const [loading, setLoading] = useState(true)
  const [saving, setSaving] = useState(false)
  const [error, setError] = useState('')
  const hostedMeta = !isSelfhostMode() && isMetaChannelPlatform(channel?.platform)
  const pendingTelegram = !isSelfhostMode() && channel?.platform === 'telegram' && channel.status === 'pending'
  const allowChanges = !hostedMeta || isChannelPlatformEnabled(channel.platform)
  const channelsPath = `/workspaces/${encodeURIComponent(workspaceId)}/channels`

  useEffect(() => {
    if (!workspaceId || !channelId) return
    const controller = new AbortController()
    request.current = controller
    getChannelRegistryItem(workspaceId, channelId, { signal: controller.signal })
      .then((ch) => {
        if (controller.signal.aborted || !ch) return
        if (!isSelfhostMode() && isMetaChannelPlatform(ch.platform)
          && (ch.id !== channelId || !actorId || ch.user_id !== actorId)) return
        setChannel(ch)
        setTitle(ch.title || '')
        setCanRead(ch.can_read ?? false)
        setCanWrite(ch.can_write ?? false)
      })
      .catch((e) => { if (!controller.signal.aborted) setError(e.message) })
      .finally(() => { if (!controller.signal.aborted) setLoading(false) })
    return () => controller.abort()
  }, [workspaceId, channelId, actorId])

  const handleSubmit = async (e, { stayOnPage = false } = {}) => {
    e?.preventDefault()
    if (!allowChanges) return false
    const signal = request.current?.signal
    setError('')
    setSaving(true)
    try {
      const saved = await updateChannelRegistryItem(workspaceId, channelId, {
        title: title.trim() || channel?.platform_channel_id,
        can_read: canRead,
        can_write: canWrite,
      })
      if (!stayOnPage && !signal?.aborted) {
        if (location.state?.fromTelegramBot && pendingTelegram && saved?.status === 'active' && saved.can_write) {
          const query = new URLSearchParams({ channel_id: saved.platform_channel_id, success: 'channel_added' })
          navigate(`/workspaces/${encodeURIComponent(workspaceId)}/migrate?${query}`, { replace: true })
        } else {
          navigate(`${channelsPath}?success=channel_updated`)
        }
      }
      return true
    } catch (e) {
      if (!signal?.aborted) setError(e.message)
      return false
    } finally {
      if (!signal?.aborted) setSaving(false)
    }
  }

  useWorkspaceSwitchGuard({
    dirty: Boolean(allowChanges && channel && (title !== (channel.title || '') || canRead !== Boolean(channel.can_read) || canWrite !== Boolean(channel.can_write))),
    busy: saving,
    onSave: () => handleSubmit(null, { stayOnPage: true }),
  })

  if (loading) {
    return (
      <AppShell title={t('editChannel.title')} actions={<Link to={channelsPath} className="btn btn-secondary btn-small">{t('common.back')}</Link>}>
        <p className="muted">{t('common.loading')}</p>
      </AppShell>
    )
  }

  if (!channel) {
    return (
      <AppShell title={t('editChannel.title')} actions={<Link to={channelsPath} className="btn btn-secondary btn-small">{t('common.back')}</Link>}>
        <p className="error">{t('editChannel.notFound')}</p>
        <Link to={channelsPath} className="btn btn-secondary">{t('common.openWorkspace')}</Link>
      </AppShell>
    )
  }

  const displayId = channel.platform === 'rss' && channel.rss_feed_url
    ? channel.rss_feed_url
    : channel.platform_channel_id

  return (
    <AppShell
      title={t(allowChanges ? 'editChannel.title' : 'editChannel.detailsTitle')}
      subtitle={`${platformLabel(channel.platform)}: ${channel.title || displayId}`}
      actions={
        <Link to={channelsPath} className="btn btn-secondary btn-small">
          {t('common.back')}
        </Link>
      }
    >
      {hostedMeta && <MetaChannelDetails channel={channel} allowChanges={allowChanges}
        addChannelPath={`${channelsPath}/add?platform=${channel.platform}`} />}
      {allowChanges && <div className="card">
        <h3><PlatformLogo platform={channel.platform} compact />{t('editChannel.settings.title')}</h3>
        <p className="muted" style={{ marginBottom: '1rem' }}>
          {t(pendingTelegram ? 'editChannel.telegramPending' : 'editChannel.settings.text')}
        </p>
        {channel.platform === 'rss' && (channel.rss_feed_url || (channel.platform_channel_id?.startsWith('http') && channel.platform_channel_id)) && (
          <p className="section-copy" style={{ marginBottom: '1rem', fontSize: '0.9rem' }}>
            <strong>{t('common.link')}:</strong>{' '}
            <a href={channel.rss_feed_url || channel.platform_channel_id} target="_blank" rel="noopener noreferrer">
              {channel.rss_feed_url || channel.platform_channel_id}
            </a>
          </p>
        )}
        <form onSubmit={handleSubmit}>
          <div className="form-group">
            <label htmlFor="edit-title">{t('common.title')}</label>
            <input
              id="edit-title"
              type="text"
              value={title}
              onChange={(e) => setTitle(e.target.value)}
              placeholder={channel.platform_channel_id}
              className="form-control"
            />
          </div>
          {channel.platform !== 'postbridge' && (
            <div className="form-group">
              <div
                className="toggle-row"
                role="button"
                tabIndex={0}
                onClick={() => setCanRead((v) => !v)}
                onKeyDown={(e) => {
                  if (e.key === 'Enter' || e.key === ' ') {
                    e.preventDefault()
                    setCanRead((v) => !v)
                  }
                }}
                aria-pressed={canRead}
              >
                <span className="toggle-switch">
                  <input
                    type="checkbox"
                    checked={canRead}
                    onChange={(e) => setCanRead(e.target.checked)}
                    tabIndex={-1}
                    aria-hidden
                  />
                  <span className="toggle-track">
                    <span className="toggle-thumb" />
                  </span>
                </span>
                <span className="toggle-label">{t('channel.canRead')}</span>
              </div>
            </div>
          )}
          {channel.platform !== 'postbridge' && (
            <div className="form-group">
              <div
                className="toggle-row"
                role="button"
                tabIndex={0}
                onClick={() => setCanWrite((v) => !v)}
                onKeyDown={(e) => {
                  if (e.key === 'Enter' || e.key === ' ') {
                    e.preventDefault()
                    setCanWrite((v) => !v)
                  }
                }}
                aria-pressed={canWrite}
              >
                <span className="toggle-switch">
                  <input
                    type="checkbox"
                    checked={canWrite}
                    onChange={(e) => setCanWrite(e.target.checked)}
                    tabIndex={-1}
                    aria-hidden
                  />
                  <span className="toggle-track">
                    <span className="toggle-thumb" />
                  </span>
                </span>
                <span className="toggle-label">{t('channel.canWrite')}</span>
              </div>
            </div>
          )}
          {error && <p className="error">{error}</p>}
          <div className="inline-actions" style={{ marginTop: '1rem' }}>
            <Link to={channelsPath} className="btn btn-secondary">
              {t('common.cancel')}
            </Link>
            <button type="submit" className="btn" disabled={saving}>
              {saving ? t('common.saving') : t('common.save')}
            </button>
          </div>
        </form>
      </div>}
    </AppShell>
  )
}
