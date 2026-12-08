import { api } from './apiClient'

export const customMcpSourcesUpdatedEvent = 'postbridge-custom-mcp-sources-updated'

function connectorPath(workspaceId, connectorId) {
  const base = `/workspaces/${encodeURIComponent(workspaceId)}/custom-mcp`
  return connectorId ? `${base}/${encodeURIComponent(connectorId)}` : base
}

const read = (path, signal) => api(path, { cache: 'no-store', signal })
const write = (path, method, data) => api(path, { method, body: JSON.stringify(data) })

export const getCustomMcpSettings = (workspaceId, signal) => read(connectorPath(workspaceId), signal)
export const listCustomMcpSources = (workspaceId, signal) => read(`${connectorPath(workspaceId)}/sources`, signal)
export const createCustomMcpConnector = (workspaceId, data) => write(connectorPath(workspaceId), 'POST', data)
export const updateCustomMcpConnector = (workspaceId, id, data) =>
  write(connectorPath(workspaceId, id), 'PATCH', data)
export const discoverCustomMcpTools = (workspaceId, { id, revision }) =>
  write(`${connectorPath(workspaceId, id)}/discover`, 'POST', { revision })
export const approveCustomMcpTools = (workspaceId, { id, revision }, audience, tools, materialProfile) =>
  write(`${connectorPath(workspaceId, id)}/approval`, 'PUT', {
    revision, enabled: true, audience, tools, material_profile: materialProfile,
  })
export const disableCustomMcpConnector = (workspaceId, { id, revision }) =>
  write(`${connectorPath(workspaceId, id)}/disable`, 'POST', { revision })
export const removeCustomMcpConnector = (workspaceId, { id, revision }) =>
  api(`${connectorPath(workspaceId, id)}?revision=${encodeURIComponent(revision)}`, { method: 'DELETE' })

export function customMcpError(t, error, surface = 'settings') {
  switch (error?.code) {
    case 'CUSTOM_MCP_PAID_REQUIRED':
      return t('customMcp.error.paid')
    case 'CUSTOM_MCP_ACCESS_DENIED':
    case 'CUSTOM_MCP_MANAGER_REQUIRED':
    case 'CUSTOM_MCP_NOT_FOUND':
      return t('customMcp.error.access')
    case 'CUSTOM_MCP_REVISION_CONFLICT':
      return t('customMcp.error.revision')
    case 'CUSTOM_MCP_REVIEW_REQUIRED':
      return t(surface === 'chat' ? 'customMcp.error.sourceReview' : 'customMcp.error.review')
    case 'CUSTOM_MCP_UNSAFE_ADDRESS':
      return t('customMcp.error.address')
    case 'CUSTOM_MCP_INVALID':
    case 'CUSTOM_MCP_ARGUMENTS_INVALID':
      return t('customMcp.error.invalid')
    case 'CUSTOM_MCP_SOURCE_FAILED':
      return t('customMcp.error.source')
    case 'CUSTOM_MCP_BUSY':
      return t('customMcp.error.busy')
    default:
      return t(surface === 'chat' ? 'customMcp.error.source' : 'customMcp.error.settings')
  }
}
