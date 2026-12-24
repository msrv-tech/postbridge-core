import { ga4Labels } from '../i18n/ga4Catalog.js'

export function renderGa4Settings(container, { locale, show, elevated, choice, saveError, choose, open, close, outcomes }) {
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
  if (outcomes) {
    const group = document.createElement('fieldset')
    const legend = document.createElement('legend')
    legend.textContent = labels.outcomeSettings
    group.append(legend)
    const outcomePrompt = document.createElement('p')
    outcomePrompt.textContent = labels.outcomePrompt
    group.append(outcomePrompt)
    if (outcomes.error) {
      const error = document.createElement('p')
      error.setAttribute('role', 'alert')
      error.textContent = labels.outcomeError
      group.append(error)
    }
    const accepted = outcomes.choice === 'accepted'
    for (const [value, label] of [
      [true, labels.outcomeAccept],
      [false, accepted ? labels.outcomeWithdraw : labels.outcomeDecline],
    ]) {
      const button = document.createElement('button')
      button.type = 'button'
      button.textContent = label
      button.disabled = outcomes.busy
      button.addEventListener('click', () => outcomes.choose(value))
      group.append(button)
    }
    section.append(group)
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
