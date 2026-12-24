export const GA4_CONSENT_KEY = 'postbridge.ga4-consent'
export const GA4_CONSENT_VERSION = 1

export function readGa4Consent() {
  try {
    const record = JSON.parse(window.localStorage.getItem(GA4_CONSENT_KEY))
    if (record?.version !== GA4_CONSENT_VERSION) return null
    return ['accepted', 'rejected'].includes(record.value) ? record.value : null
  } catch {
    return null
  }
}

export function saveGa4Consent(value) {
  if (!['accepted', 'rejected'].includes(value)) return false
  try {
    window.localStorage.setItem(GA4_CONSENT_KEY, JSON.stringify({
      version: GA4_CONSENT_VERSION,
      value,
    }))
    return true
  } catch {
    return false
  }
}
