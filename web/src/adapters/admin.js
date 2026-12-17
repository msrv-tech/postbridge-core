import { api, getToken } from './apiClient'
import { fetchAppJson, isSelfhostMode } from './runtime'
import { buildSelfhostWorkspace } from './workspace'

export async function listAdminWorkspaces() {
  if (isSelfhostMode()) {
    let session = null
    try {
      session = await fetchAppJson('/session', {
        headers: getToken() ? { Authorization: `Bearer ${getToken()}` } : {},
      })
    } catch {
      return { items: [] }
    }
    return {
      items: session?.tenant ? [buildSelfhostWorkspace(session.tenant)] : [],
    }
  }
  return api('/admin/workspaces')
}

const generationModePath = '/admin/video-generation-mode'

export function getVideoGenerationMode(signal) {
  return api(generationModePath, { signal, cache: 'no-store' })
}

export function setVideoGenerationMode(intent, signal) {
  return api(generationModePath, { method: 'PUT', body: JSON.stringify(intent), signal })
}
