import { GA4_CONSENT_KEY, readGa4Consent, saveGa4Consent } from './consent.js'
import { renderGa4Settings } from './settings.js'
import { OUTCOME_CONSENT_CHANGED, outcomeConsent, outcomeConsentStorage, revokeOutcomeConsentIfPresent, setOutcomeConsent } from './outcomeConsent.js'
import { publicPageView } from './payload.js'
import { createPublicRelay } from './outcomeFrame.js'
import { createGa4Frame } from './tagFrame.js'

export function createPublicGa4(container, config) {
  let display
  let visit
  let frame
  let queue = []
  let blocked = false
  let inactive = false
  let expanded = false
  let requestedSettings = false
  let saveError = false
  let outcomeBusy = false
  let outcomeError = false

  function stop() {
    frame?.close()
    frame = undefined
    queue = []
  }

  function flush() {
    if (inactive || blocked || !visit || readGa4Consent() !== 'accepted') {
      stop()
      return
    }
    while (queue.length && frame?.send(queue[0])) queue.shift()
  }

  function sync() {
    if (inactive || blocked || !visit || readGa4Consent() !== 'accepted') {
      stop()
      return
    }
    if (!visit.requested) {
      visit.requested = true
      queue.push(visit.payload)
      frame ||= config.outcomesFrame
        ? createPublicRelay(config.outcomesFrame, config.measurementId, flush)
        : createGa4Frame(config.measurementId, flush)
      flush()
    }
  }

  function render() {
    if (inactive) return
    const loginSettings = display?.login && config.outcomesFrame
    if (!display || (!visit && !requestedSettings && !loginSettings)) {
      container.className = ''
      container.replaceChildren()
      return
    }
    if (!document.getElementById('postbridge-ga4-style')) {
      const style = document.createElement('link')
      style.id = 'postbridge-ga4-style'
      style.rel = 'stylesheet'
      style.href = '/assets/postbridge-ga4-settings.css'
      document.head.append(style)
    }
    const choice = readGa4Consent()
    const outcomes = config.outcomesFrame ? {
      choice: outcomeConsent(),
      busy: outcomeBusy,
      error: outcomeError,
      choose: chooseOutcome,
    } : null
    renderGa4Settings(container, {
      locale: display.locale,
      show: expanded || requestedSettings || !choice || Boolean(outcomes && !outcomes.choice),
      outcomes,
      elevated: expanded || requestedSettings,
      choice,
      saveError,
      choose,
      close() {
        expanded = false
        requestedSettings = false
        render()
      },
      open() {
        expanded = true
        render()
      },
    })
  }

  async function chooseOutcome(accepted) {
    if (outcomeBusy) return
    outcomeBusy = true
    outcomeError = false
    render()
    const saved = await setOutcomeConsent(accepted)
    outcomeBusy = false
    outcomeError = !saved
    if (accepted && saved && outcomeConsent() === 'accepted') {
      if (inactive) saveGa4Consent('accepted')
      else choose('accepted')
    } else {
      render()
    }
  }

  function choose(value) {
    if (value === 'rejected') revokeOutcomeConsentIfPresent()
    saveError = !saveGa4Consent(value)
    blocked = saveError || value === 'rejected'
    expanded = saveError
    if (!saveError) requestedSettings = false
    sync()
    render()
  }

  function update(options) {
    const newSettingsLink = options.settings && !display?.settings
    const enteredPublicPage = options.page && options.key !== display?.key
    display = options
    if (newSettingsLink) requestedSettings = true
    else if (enteredPublicPage) requestedSettings = false
    if (!options.page) {
      visit = undefined
      expanded = false
    } else if (visit?.key !== options.key) {
      expanded = options.settings
      visit = {
        key: options.key,
        payload: publicPageView(options.page, window.location.href, document.referrer, config.campaigns),
        requested: false,
      }
    } else if (newSettingsLink) {
      expanded = true
    }
    sync()
    render()
  }

  function onStorage(event) {
    if (outcomeConsentStorage(event)) render()
    if (event.key !== GA4_CONSENT_KEY && event.key !== null) return
    blocked = false
    saveError = false
    sync()
    render()
  }

  function onHide() {
    inactive = true
    visit = undefined
    stop()
  }

  function onShow(event) {
    if (event.persisted && display) {
      inactive = false
      update(display)
    }
  }

  window.addEventListener('storage', onStorage)
  window.addEventListener(OUTCOME_CONSENT_CHANGED, render)
  window.addEventListener('pagehide', onHide)
  window.addEventListener('pageshow', onShow)
  return {
    update,
    dispose() {
      onHide()
      container.replaceChildren()
      window.removeEventListener('storage', onStorage)
      window.removeEventListener(OUTCOME_CONSENT_CHANGED, render)
      window.removeEventListener('pagehide', onHide)
      window.removeEventListener('pageshow', onShow)
    },
  }
}
