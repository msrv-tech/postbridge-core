import { ga4Labels } from '../i18n/ga4Catalog.js'

export function renderGa4Settings(container, { locale, show, elevated, choice, saveError, choose, open, close }) {
  const labels = ga4Labels[locale] || ga4Labels.en
  container.className = elevated ? 'postbridge-ga4-settings postbridge-ga4-settings-open' : 'postbridge-ga4-settings'
  if (!show) {
    const button = document.createElement('button')
    button.type = 'button'
    button.textContent = labels.title
    button.addEventListener('click', open)
    container.replaceChildren(button)
    return
  }

  const section = document.createElement('section')
  section.setAttribute('aria-label', labels.title)
  const prompt = document.createElement('p')
  prompt.textContent = labels.prompt + ' '
  const privacy = document.createElement('a')
  privacy.href = '/privacy'
  privacy.textContent = labels.privacy
  prompt.append(privacy)
  section.append(prompt)

  if (saveError) {
    const error = document.createElement('p')
    error.setAttribute('role', 'alert')
    error.textContent = labels.error
    section.append(error)
  }
  for (const [value, key] of [
    ['accepted', 'accept'],
    ['rejected', choice === 'accepted' ? 'withdraw' : 'reject'],
  ]) {
    const button = document.createElement('button')
    button.type = 'button'
    button.textContent = labels[key]
    button.addEventListener('click', () => choose(value))
    section.append(button)
  }
  if (elevated || (choice && !saveError)) {
    const dismiss = document.createElement('button')
    dismiss.type = 'button'
    dismiss.textContent = labels.close
    dismiss.addEventListener('click', close)
    section.append(dismiss)
  }
  container.replaceChildren(section)
}
