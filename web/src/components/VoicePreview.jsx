import { useI18n } from '../i18n'
import { supportedVoice } from '../videoSpeechPreferences'

export function VideoVoiceChoice({ voices, voice, language, disabled, onChange }) {
  const { t } = useI18n()
  if (!voices.length) return null
  const selected = supportedVoice(voices, voice)
  return <>
    <label>{t('videoVoice.voice')}<select value={selected} disabled={disabled} onChange={(event) => onChange(event.target.value)}>
      {voices.map((value) => <option key={value} value={value}>{t(`videoVoice.voice.${value}`, { defaultValue: value })}</option>)}
    </select></label>
    <VoicePreview language={language} voice={selected} />
  </>
}

export default function VoicePreview({ language, voice }) {
  const { t } = useI18n()
  if (!['ru', 'en'].includes(language) || !['Kore', 'Charon', 'Puck'].includes(voice)) return null
  return <details className="voice-preview" key={`${language}-${voice}`}>
    <summary>{t('videoVoice.listenSample')}</summary>
    <audio controls preload="none" src={`${import.meta.env.BASE_URL}voice-samples/${language}-${voice}.mp3`} aria-label={t('videoVoice.listenSample')} />
    <small className="muted">{t('videoVoice.sampleHint')}</small>
  </details>
}
