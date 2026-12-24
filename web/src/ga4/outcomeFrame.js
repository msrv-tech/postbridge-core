const CHANNEL = 'postbridge-ga4-outcome-v1'

function openRelay(url, kind, ready) {
  const frame = document.createElement('iframe')
  frame.hidden = true
  frame.className = 'ym-hide-content'
  frame.title = 'Postbridge Google Analytics'
  frame.sandbox = 'allow-scripts allow-same-origin'
  frame.referrerPolicy = 'no-referrer'
  frame.src = url.href
  let connected = false

  function onMessage(event) {
    if (event.source === frame.contentWindow && event.origin === url.origin && event.data === CHANNEL) {
      window.removeEventListener('message', onMessage)
      connected = true
      ready()
    }
  }

  window.addEventListener('message', onMessage)
  document.body.append(frame)
  return {
    send(message) {
      if (!connected) return false
      frame.contentWindow?.postMessage({ channel: CHANNEL, kind, ...message }, url.origin)
      return true
    },
    close() {
      connected = false
      window.removeEventListener('message', onMessage)
      frame.remove()
    },
  }
}

export function openOutcomeFrame(url, ready) {
  const relay = openRelay(url, 'outcome', ready)
  return {
    send(measurementId, event) {
      return relay.send({ measurementId, event })
    },
    close: relay.close,
  }
}

export function createPublicRelay(url, measurementId, ready) {
  const relay = openRelay(url, 'public-view', ready)
  return {
    send(view) {
      return relay.send({ measurementId, view })
    },
    close: relay.close,
  }
}
