import { VideoVoiceChoice } from './VoicePreview'
import { useI18n } from '../i18n'
import { hasDuplicateVoiceVariants, narrationStyles, speechVoices, voiceVariant } from '../videoSpeechPreferences'

export default function VideoVariantChoices({ value, onChange, disabled, voices = speechVoices(), languages = ['ru', 'en'] }) {
  const { t } = useI18n()
  const change = (index, key, item) => onChange(value.map((v, i) => i === index ? { ...v, [key]: item } : v))
  const used = new Set(value.map(variant => JSON.stringify(voiceVariant(variant, voices))))
  const candidates = [...languages].reverse().flatMap(language => voices.length
    ? voices.map(voice => ({ language, voice, voice_style: 'neutral' }))
    : narrationStyles.map(voice_style => ({ language, voice_style })))
  const next = candidates.find(variant => !used.has(JSON.stringify(variant)))
  return <div className="video-variants">
    <p className="muted">{t('videoBatch.reuse')}</p>
    {value.map((v, index) => <fieldset key={index} disabled={disabled}>
      <legend>{t('videoBatch.variant', { number: index + 1 })}</legend>
      <label>{t('videoVoice.language')}<select value={v.language} onChange={(e) => change(index, 'language', e.target.value)}>{languages.map((l) => <option value={l} key={l}>{t(`videoVoice.language.${l}`)}</option>)}</select></label>
      <VideoVoiceChoice voices={voices} voice={v.voice} language={v.language} onChange={(voice) => change(index, 'voice', voice)} />
      <label>{t('videoVoice.style')}<select value={v.voice_style} onChange={(e) => change(index, 'voice_style', e.target.value)}>{narrationStyles.map((s) => <option value={s} key={s}>{t(`videoVoice.style.${s}`)}</option>)}</select></label>
      <button type="button" className="btn btn-secondary btn-small" onClick={() => onChange(value.filter((_, i) => i !== index))}>{t('common.delete')}</button>
    </fieldset>)}
    {hasDuplicateVoiceVariants(value, voices) && <p className="error" role="alert">{t('videoBatch.duplicateVariant')}</p>}
    {value.length < 6 && next && <button type="button" disabled={disabled} className="btn btn-secondary btn-small" onClick={() => onChange([...value, next])}>{t('videoBatch.addVariant')}</button>}
  </div>
}
