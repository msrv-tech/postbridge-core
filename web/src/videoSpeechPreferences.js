export const narrationStyles = ['neutral', 'warm', 'energetic']
const legacyVoices = ['Kore', 'Charon', 'Puck']

export function speechVoices(capabilities) {
  return capabilities?.speech_voices ?? legacyVoices
}

export function supportedVoice(voices, preferred) {
  return voices.includes(preferred) ? preferred : voices[0]
}

export function voiceSelection(voices, preferred) {
  const voice = supportedVoice(voices, preferred)
  return voice ? { voice } : {}
}

export function voiceVariant(variant, voices) {
  return {
    language: variant.language,
    ...voiceSelection(voices, variant.voice),
    voice_style: variant.voice_style || 'neutral',
  }
}

export function hasDuplicateVoiceVariants(variants, voices) {
  const keys = new Set(variants.map(variant => JSON.stringify(voiceVariant(variant, voices))))
  return keys.size !== variants.length
}
