import { useEffect } from 'react'
import { useAuth } from '../useAuth'
import { loadPublicGa4Config } from '../ga4/config'
import { startOutcomeClaims } from '../ga4/outcomeClaims'
import { OUTCOME_CONSENT_CHANGED, outcomeConsent, outcomeConsentStorage } from '../ga4/outcomeConsent'

export default function AnalyticsOutcomes() {
  const { user, loading } = useAuth()

  useEffect(() => {
    if (loading || !user) return undefined
    let current = true
    let running = false
    let close
    let generation = 0

    function stop() {
      running = false
      generation += 1
      close?.()
      close = undefined
    }

    async function synchronize() {
      if (outcomeConsent() !== 'accepted') {
        stop()
        return
      }
      if (!current || running) return
      running = true
      const request = ++generation
      const config = await loadPublicGa4Config()
      if (current && request === generation && config?.outcomesFrame && outcomeConsent() === 'accepted') {
        close = startOutcomeClaims(config)
      }
    }

    function onStorage(event) {
      if (outcomeConsentStorage(event)) void synchronize()
    }

    void synchronize()
    window.addEventListener('storage', onStorage)
    window.addEventListener(OUTCOME_CONSENT_CHANGED, synchronize)
    window.addEventListener('pagehide', stop)
    window.addEventListener('pageshow', synchronize)
    return () => {
      current = false
      stop()
      window.removeEventListener('storage', onStorage)
      window.removeEventListener(OUTCOME_CONSENT_CHANGED, synchronize)
      window.removeEventListener('pagehide', stop)
      window.removeEventListener('pageshow', synchronize)
    }
  }, [loading, user])

  return null
}
