import { preferredWorkspaceId } from '../adapters/workspace'
import { clearToken } from '../adapters/sessionToken'
import { Navigate, useNavigate } from 'react-router-dom'
import { useAuth } from '../useAuth'
import { useI18n } from '../i18n'
import { isSelfhostMode } from '../adapters/runtime'
import AppShell from '../components/AppShell'
import CreateWorkspaceButton from '../components/CreateWorkspaceButton'
import LoadingSkeleton from '../components/LoadingSkeleton'

/** Redirects global /settings to the account’s last selected workspace. */
export default function SettingsRedirect() {
  const { user, loading } = useAuth()
  const { t } = useI18n()
  const navigate = useNavigate()
  if (loading) return <LoadingSkeleton />
  const id = preferredWorkspaceId(user)
  if (!id) {
    if (!user || isSelfhostMode()) return <Navigate to="/" replace />
    return <AppShell title={t('workspace.title')} workspaceId={null} actions={
      <button type="button" className="btn btn-secondary btn-small" onClick={() => {
        clearToken()
        navigate('/login')
      }}>{t('settings.logout')}</button>
    }>
      <div className="card">
        <p>{t('workspace.empty')}</p>
        <CreateWorkspaceButton className="btn" />
      </div>
    </AppShell>
  }
  return <Navigate to={`/workspaces/${id}/settings`} replace />
}
