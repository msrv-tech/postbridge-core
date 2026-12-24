const site = new URL(import.meta.env.VITE_POSTBRIDGE_PUBLIC_BASE_URL || 'https://postbridge.io')
let configuration

function canLoadPublicGa4Config() {
  return import.meta.env.VITE_POSTBRIDGE_APP_MODE === 'saas'
    && site.origin === window.location.origin
    && (site.hostname === 'postbridge.ru' || site.hostname === 'postbridge.io')
}

export function loadPublicGa4Config() {
  if (!canLoadPublicGa4Config()) return Promise.resolve(null)
  configuration ||= fetch('/api/public-ga4', {
    credentials: 'omit',
    cache: 'no-store',
    referrerPolicy: 'no-referrer',
  }).then(async response => {
    if (!response.ok) return null
    const data = await response.json()
    if (typeof data?.measurement_id !== 'string' || !/^G-[A-Z0-9]{6,20}$/.test(data.measurement_id)) return null
    const campaigns = Array.isArray(data.campaigns) ? data.campaigns : []
    const expectedFrame = new URL('/outcome-frame.html', 'https://www.' + site.hostname)
    const outcomesFrame = data.outcomes_enabled === true && data.outcomes_frame_url === expectedFrame.href
      ? expectedFrame
      : null
    return { measurementId: data.measurement_id, campaigns: new Set(campaigns), outcomesFrame }
  }).catch(() => null)
  return configuration
}
