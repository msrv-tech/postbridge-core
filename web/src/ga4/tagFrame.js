// Keeps the SDK's default document URL, title and referrer neutral. The frame
// is same-origin so its tag can use the site's analytics cookies.
export function createGa4Frame(id, ready) {
  const element = document.createElement('iframe')
  element.hidden = true
  element.className = 'ym-hide-content'
  element.title = 'Postbridge Google Analytics'
  element.referrerPolicy = 'no-referrer'
  element.src = '/assets/postbridge-ga4-frame.html'
  let target
  let started = false

  element.addEventListener('load', () => {
    const frame = element.contentWindow
    if (!frame?.document.querySelector('meta[name="postbridge-ga4-frame"]')) return
    target = frame
    ready()
  }, { once: true })
  document.body.append(element)

  function setUp(fields) {
    target.dataLayer = []
    target.gtag = function gtag() { target.dataLayer.push(arguments) }
    target.gtag('consent', 'default', {
      analytics_storage: 'granted',
      ad_storage: 'denied',
      ad_user_data: 'denied',
      ad_personalization: 'denied',
    })
    // The SDK can emit its startup view before destination-level config is applied.
    target.gtag('set', { send_page_view: false })
    target.gtag('js', new Date())
    target.gtag('config', id, {
      send_page_view: false,
      allow_google_signals: false,
      allow_ad_personalization_signals: false,
      ...fields,
    })
    const script = target.document.createElement('script')
    script.async = true
    script.referrerPolicy = 'no-referrer'
    script.src = 'https://www.googletagmanager.com/gtag/js?id=' + encodeURIComponent(id)
    target.document.head.append(script)
    started = true
  }

  return {
    send(view) {
      if (!target) return false
      const fields = {
        page_location: view.location,
        page_title: view.title,
        page_referrer: view.referer,
        ...view.attribution,
      }
      if (!started) setUp(fields)
      target.gtag('event', 'page_view', { send_to: id, ...fields })
      return true
    },
    close() {
      if (started) {
        target['ga-disable-' + id] = true
        if (Array.isArray(target.dataLayer)) target.dataLayer.length = 0
      }
      element.remove()
    },
  }
}
