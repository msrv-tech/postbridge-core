import { GA4_CONSENT_KEY, readGa4Consent, saveGa4Consent } from './consent.js'
import { renderGa4Settings } from './settings.js'
import { publicPageView } from './payload.js'
import { createGa4Frame } from './tagFrame.js'

export function createPublicGa4(container, config) {
  let display
  let visit
  let frame
  let queue = []
  let blocked = false
  let expanded = false
  let requestedSettings = false
  let saveError = false

  function stop() {
    frame?.close()
    frame = undefined
    queue = []
  }

  function flush() {
    if (blocked || !visit || readGa4Consent() !== 'accepted') {
      stop()
      return
    }
    while (queue.length && frame?.send(queue[0])) queue.shift()
  }

  function sync() {
    if (blocked || !visit || readGa4Consent() !== 'accepted') {
      stop()
      return
    }
    if (!visit.requested) {
      visit.requested = true
      queue.push(visit.payload)
      frame ||= createGa4Frame(config.measurementId, flush)
      flush()
    }
  }

  function render() {
    if (!visit && !requestedSettings) {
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
    renderGa4Settings(container, {
      locale: display.locale,
      show: expanded || requestedSettings || !choice,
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

  function choose(value) {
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
    if (event.key !== GA4_CONSENT_KEY && event.key !== null) return
    blocked = false
    saveError = false
    sync()
    render()
  }

  function onShow(event) {
    if (event.persisted && display) {
      visit = undefined
      update(display)
    }
  }

  window.addEventListener('storage', onStorage)
  window.addEventListener('pagehide', stop)
  window.addEventListener('pageshow', onShow)
  return {
    update,
    dispose() {
      stop()
      container.replaceChildren()
      window.removeEventListener('storage', onStorage)
      window.removeEventListener('pagehide', stop)
      window.removeEventListener('pageshow', onShow)
    },
  }
}
