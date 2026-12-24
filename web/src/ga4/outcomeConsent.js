const KEY = 'postbridge.ga4-outcomes-consent'
export const OUTCOME_CONSENT_CHANGED = 'postbridge-ga4-outcome-consent'
const VERSION = 2
const MAX_CONSENT_SECONDS = 24 * 60 * 60
let inFlight
let blocked = false

function record() {
  try {
    const value = JSON.parse(window.localStorage.getItem(KEY))
    return value?.version === VERSION ? value : null
  } catch {
    return null
  }
}

function store(value) {
  try {
    window.localStorage.setItem(KEY, JSON.stringify({ version: VERSION, ...value }))
    window.dispatchEvent(new Event(OUTCOME_CONSENT_CHANGED))
    return true
  } catch {
    return false
  }
}

export function outcomeConsent() {
  const saved = record()
  if (blocked || saved?.value === 'rejected') return 'rejected'
  if (saved?.value === 'accepted' && Date.now() < saved.expiresAt) return 'accepted'
  return null
}

async function notifyServer(accepted) {
  try {
    const response = await fetch('/auth/analytics-outcomes/consent', {
      method: 'POST',
      credentials: 'same-origin',
      cache: 'no-store',
      referrerPolicy: 'no-referrer',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ version: VERSION, accepted }),
      signal: AbortSignal.timeout(2500),
    })
    if (response.status !== 204) return null
    if (!accepted) return { accepted }
    const seconds = Number(response.headers.get('X-Analytics-Consent-Max-Age'))
    if (!Number.isInteger(seconds) || seconds < 1 || seconds > MAX_CONSENT_SECONDS) return null
    return { accepted, expiresAt: Date.now() + seconds * 1000 }
  } catch {
    return null
  }
}

export function setOutcomeConsent(accepted) {
  const locks = navigator.locks
  const operation = window.crypto.randomUUID()
  const pending = { value: accepted ? 'pending' : 'rejected', operation }
  if (!accepted) {
    blocked = false
    if (!store(pending)) {
      blocked = true
      window.dispatchEvent(new Event(OUTCOME_CONSENT_CHANGED))
    }
  } else {
    blocked = false
    if (!locks || !store(pending)) return Promise.resolve(false)
  }
  async function synchronize() {
    if (accepted && record()?.operation !== operation) return false
    const saved = await notifyServer(accepted)
    if (!accepted) return Boolean(saved)
    if (record()?.operation !== operation) return false
    if (!saved) {
      store({ value: 'rejected' })
      return false
    }
    const recorded = store({ value: 'accepted', expiresAt: saved.expiresAt })
    if (!recorded) await notifyServer(false)
    return recorded
  }
  const request = locks ? locks.request(KEY, { signal: AbortSignal.timeout(2800) }, synchronize).catch(() => false) : synchronize()
  inFlight = request
  request.then(() => { if (inFlight === request) inFlight = undefined })
  return request
}

export function pendingOutcomeConsent() {
  if (inFlight) {
    return Promise.race([
      inFlight,
      new Promise(resolve => window.setTimeout(resolve, 2800)),
    ])
  }
  if (record()?.value !== 'pending' || !navigator.locks) return undefined
  return navigator.locks.request(KEY, { signal: AbortSignal.timeout(2800) }, () => {}).catch(() => {})
}

export function revokeOutcomeConsentIfPresent() {
  const value = record()
  if (value?.value === 'accepted' || value?.value === 'pending') void setOutcomeConsent(false)
}

export function outcomeConsentStorage(event) {
  return event.key === KEY || event.key === null
}
