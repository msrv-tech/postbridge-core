import { loadPublicGa4Config } from './config.js'
import { createPublicGa4 } from './controller.js'

const container = document.getElementById('postbridge-ga4')
if (container) {
  loadPublicGa4Config().then(config => {
    if (!config) return
    createPublicGa4(container, config).update({
      key: window.location.pathname,
      page: container.dataset.page,
      locale: document.documentElement.lang,
      settings: new URLSearchParams(window.location.search).get('ga4-settings') === '1',
    })
  })
}
