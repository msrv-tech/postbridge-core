import { useI18n } from '../i18n'

const languages = ['ru', 'en']
const copyLimits = { title_prefix_by_language: 60, description_suffix_by_language: 360, signature_by_language: 120 }
const copyFields = Object.keys(copyLimits)

export function publicationCopyPayload(copy) {
  const values = copyFields.map((key) => [key, Object.fromEntries(languages
    .map((language) => [language, copy[key]?.[language]?.trim() || ''])
    .filter(([, value]) => value))])
  return {
    ...Object.fromEntries(values.filter(([, value]) => Object.keys(value).length)),
    ...(copy.public_url?.trim() ? { public_url: copy.public_url.trim() } : {}),
  }
}

export function publicationCopyValid(copy) {
  if (!Object.keys(copy).length) return false
  for (const key of copyFields) {
    if (Object.values(copy[key] || {}).some((text) => Array.from(text).length > copyLimits[key] || /[\p{C}<>]/u.test(text))) return false
  }
  if (!copy.public_url) return true
  if (copy.public_url.length > 240 || /[^!-~]|[\\<>]/u.test(copy.public_url)) return false
  try {
    const url = new URL(copy.public_url)
    return url.protocol === 'https:' && url.hostname.includes('.') && !url.username && !url.password
      && !url.port && !/\.(?:localhost|local|internal|test|example|invalid)$/.test(url.hostname)
      && !/^\d+\.\d+\.\d+\.\d+$/.test(url.hostname)
  } catch {
    return false
  }
}

export function outroPayload(outro) {
  const text = outro.text?.trim()
  const localized = Object.fromEntries(languages.map((key) => [key, outro.text_by_language?.[key]?.trim() || ''])
    .filter(([, value]) => value))
  return { ...(text ? { text } : {}), text_by_language: localized, duration_seconds: Number(outro.duration_seconds ?? 1.2) }
}

export function outroValid(outro, activeLanguages) {
  const texts = [outro.text, ...Object.values(outro.text_by_language)].filter(Boolean)
  const unsafe = /[\p{Cc}\p{Cf}\p{Zl}\p{Zp}]/u
  return activeLanguages.every((language) => outro.text_by_language[language] || outro.text)
    && texts.every((text) => Array.from(text).length <= 72 && !unsafe.test(text))
    && outro.duration_seconds >= 1 && outro.duration_seconds <= 1.5
}

export function PublicationCopyFields({ copy, onChange }) {
  const { t } = useI18n()
  return <>
    <p className="muted">{t('videoBranding.copyHint')}</p>
    {languages.map((language) => <fieldset key={language}>
      <legend>{t(`videoVoice.language.${language}`)}</legend>
      {copyFields.map((key) => <label key={key}>{t(`videoBranding.${key}`)}
        <input value={copy[key]?.[language] || ''} onChange={(event) => onChange({
          ...copy, [key]: { ...copy[key], [language]: event.target.value },
        })} />
      </label>)}
    </fieldset>)}
    <label>{t('videoBranding.public_url')}<input type="url" value={copy.public_url || ''}
      onChange={(event) => onChange({ ...copy, public_url: event.target.value })} /></label>
  </>
}

export function VideoOutroFields({ outro, onChange }) {
  const { t } = useI18n()
  return <fieldset>
    <legend>{t('videoBranding.outro')}</legend>
    <p className="muted">{t('videoBranding.outroHint')}</p>
    <label>{t('videoBranding.outroFallback')}<input value={outro.text || ''}
      onChange={(event) => onChange({ ...outro, text: event.target.value })} /></label>
    {languages.map((language) => <label key={language}>
      {t('videoBranding.outroLocalized', { language: t(`videoVoice.language.${language}`) })}
      <input value={outro.text_by_language?.[language] || ''} onChange={(event) => onChange({
        ...outro, text_by_language: { ...outro.text_by_language, [language]: event.target.value },
      })} />
    </label>)}
    <label>{t('videoBranding.outroDuration')}<input type="number" min="1" max="1.5" step="any"
      value={outro.duration_seconds ?? 1.2} onChange={(event) => onChange({ ...outro, duration_seconds: event.target.value })} /></label>
  </fieldset>
}

export default function VideoScheduleBranding({ copy, outro, sceneCount }) {
  const { t, locale } = useI18n()
  if (copy === undefined && outro === undefined && sceneCount == null) return null
  return <div style={{ overflowWrap: 'anywhere' }}>
    {sceneCount != null && <p>{t('videoBranding.storyboardCount', { count: sceneCount })}</p>}
    {copy === null && <p>{t('videoBranding.copyRemoved')}</p>}
    {copy && <section aria-label={t('videoBranding.copy')}>
      <strong>{t('videoBranding.copy')}</strong>
      {languages.map((language) => {
        const fields = copyFields.filter((key) => copy[key]?.[language])
        return fields.length > 0 && <div key={language} lang={language}>
          <p>{t(`videoVoice.language.${language}`)}</p>
          <dl>{fields.map((key) => <div key={key}><dt>{t(`videoBranding.${key}`)}</dt>
            <dd>{copy[key][language]}</dd></div>)}</dl>
        </div>
      })}
      {copy.public_url && <dl><dt>{t('videoBranding.public_url')}</dt><dd>{copy.public_url}</dd></dl>}
    </section>}
    {outro === null && <p>{t('videoBranding.outroRemoved')}</p>}
    {outro && <section aria-label={t('videoBranding.outro')}>
      <strong>{t('videoBranding.outro')}</strong>
      <dl>
        {outro.text && <div><dt>{t('videoBranding.outroFallback')}</dt><dd>{outro.text}</dd></div>}
        {languages.filter((language) => outro.text_by_language?.[language]).map((language) =>
          <div key={language}><dt>{t(`videoVoice.language.${language}`)}</dt><dd lang={language}>{outro.text_by_language[language]}</dd></div>)}
        <dt>{t('videoBranding.outroDuration')}</dt>
        <dd>{new Intl.NumberFormat(locale).format(outro.duration_seconds ?? 1.2)}</dd>
      </dl>
    </section>}
  </div>
}
