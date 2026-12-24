import { getToken } from '../adapters/sessionToken.js'
import { getWorkspaceSession } from '../adapters/workspaceSession.js'
import { openOutcomeFrame } from './outcomeFrame.js'
import { outcomeConsent } from './outcomeConsent.js'

const ENDPOINTS = [
  ['sign_up', '/auth/analytics-outcomes/signup/claim'],
  ['first_publication', '/auth/analytics-outcomes/first-publication/claim'],
]

export function startOutcomeClaims(config) {
  const token = getToken()
  const completed = new Set()
  const abort = new AbortController()
  let frame
  let connected = false
  let inProgress = false
  let timer
  let readyTimer

  function hasConsent() {
    return !abort.signal.aborted && outcomeConsent() === 'accepted'
      && Boolean(token) && getToken() === token && !getWorkspaceSession()
  }

  async function claim(expected, endpoint) {
    let response
    try {
      response = await fetch(endpoint, {
        method: 'POST',
        credentials: 'same-origin',
        cache: 'no-store',
        referrerPolicy: 'no-referrer',
        headers: { Authorization: 'Bearer ' + token },
        signal: AbortSignal.any([abort.signal, AbortSignal.timeout(6500)]),
      })
    } catch {
      completed.add(expected)
      return
    }
    if (response.status === 204) return
    completed.add(expected)
    if (response.status !== 200 || !hasConsent() || document.visibilityState !== 'visible') return
    const receipt = await response.json().catch(() => null)
    if (receipt?.event === expected && Object.keys(receipt).length === 1 && hasConsent()
        && document.visibilityState === 'visible') {
      frame?.send(config.measurementId, expected)
    }
  }

  async function check() {
    if (!hasConsent()) {
      close()
      return
    }
    if (!connected || inProgress || document.visibilityState !== 'visible') return
    inProgress = true
    try {
      for (const [event, endpoint] of ENDPOINTS) {
        if (!hasConsent() || document.visibilityState !== 'visible') break
        if (!completed.has(event)) await claim(event, endpoint)
      }
    } finally {
      inProgress = false
    }
  }

  function close() {
    abort.abort()
    window.clearTimeout(readyTimer)
    window.clearInterval(timer)
    document.removeEventListener('visibilitychange', check)
    window.removeEventListener('pagehide', close)
    frame?.close()
  }

  if (!hasConsent() || !config.outcomesFrame) return close
  frame = openOutcomeFrame(config.outcomesFrame, () => {
    window.clearTimeout(readyTimer)
    connected = true
    void check()
  })
  readyTimer = window.setTimeout(close, 4500)
  timer = window.setInterval(check, 30000)
  document.addEventListener('visibilitychange', check)
  window.addEventListener('pagehide', close)
  return close
}
