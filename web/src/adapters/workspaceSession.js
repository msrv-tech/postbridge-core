const STORAGE_KEY = 'postbridge_workspace_entry'

export function getWorkspaceSession() {
  if (typeof window === 'undefined') return null
  let raw
  try { raw = window.sessionStorage.getItem(STORAGE_KEY) } catch { return null }
  if (raw === null) return null
  try {
    const session = JSON.parse(raw)
    // Keep an expired or damaged entry isolated from the account in other tabs.
    return session && typeof session === 'object' ? session : {}
  } catch {
    return {}
  }
}

export function endWorkspaceSession() {
  const session = getWorkspaceSession()
  if (session === null) return false
  try {
    window.sessionStorage.setItem(STORAGE_KEY, JSON.stringify({ ...session, token: null }))
  } catch { /* The browser may have disabled writes to session storage. */ }
  return true
}

export function telegramBridgePath(workspaceId) {
  const session = getWorkspaceSession()
  if (!session || session.workspaceId !== workspaceId || typeof session.telegramBridgePath !== 'string') return null
  const prefix = `/workspaces/${encodeURIComponent(workspaceId)}/external-apps/`
  const path = session.telegramBridgePath
  if (!path.startsWith(prefix) || !/^[a-z0-9-]+\/telegram-bridge$/.test(path.slice(prefix.length))) return null
  return path
}
