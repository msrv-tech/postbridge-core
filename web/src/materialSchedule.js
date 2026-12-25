export const MATERIAL_RULES_VERSION = 'material_rules.v2'

export const materialRuleLimits = {
  required_facts: { min: 1, max: 12 },
  date_precision: { min: 0, max: 4 },
  group_by: { min: 1, max: 3 },
  repeat_key: { min: 1, max: 4 },
}

const commonFacts = new Set([
  'record.identity', 'title', 'creator', 'object_type', 'date.text', 'date.year', 'place.label', 'episode.theme',
])
const datePrecisions = new Set(['exact', 'range', 'approximate', 'stated'])

export function materialSourceIds(source) {
  return (Array.isArray(source?.providers) ? source.providers : [source?.provider]).filter(
    id => typeof id === 'string' && id.length > 0,
  )
}

export function materialEditorCapabilities(value) {
  if (value?.version !== MATERIAL_RULES_VERSION || !Array.isArray(value.sources)) return null
  return {
    ...value,
    sources: value.sources.filter(source =>
      typeof source?.id === 'string' && typeof source.name === 'string' && source.name.trim() &&
      Array.isArray(source.verified_fact_fields) && Array.isArray(source.date_precisions)),
  }
}

export function materialFieldLabel(field, labels, t) {
  if (Object.hasOwn(labels || {}, field) && typeof labels[field] === 'string' && labels[field]) {
    return labels[field]
  }
  if (commonFacts.has(field)) return t(`materialSelection.editor.field.${field}`)
  if (typeof field === 'string' && /^facts\.[a-z][a-z0-9_]{0,47}$/.test(field)) {
    return t('materialSelection.editor.registeredField', { field: field.slice('facts.'.length).replaceAll('_', ' ') })
  }
  return t('materialSelection.editor.unknownField')
}

export function materialRuleChoices(key, sources) {
  if (!sources.length) return []
  function fields(source) {
    if (key === 'date_precision') return source.date_precisions
    return key === 'repeat_key'
      ? [...source.verified_fact_fields, 'episode.theme']
      : source.verified_fact_fields
  }
  const [first, ...others] = sources
  return [...new Set(fields(first))].filter(field =>
    typeof field === 'string' &&
    (key === 'date_precision' ? datePrecisions.has(field) : (key === 'repeat_key' || field !== 'episode.theme')) &&
    others.every(source => fields(source).includes(field)),
  )
}

function hasCompatibleRules(rules, sources) {
  return Object.entries(materialRuleLimits).every(([key, { min, max }]) => {
    const chosen = rules[key]
    const supported = materialRuleChoices(key, sources)
    return Array.isArray(chosen) && chosen.length >= min && chosen.length <= max &&
      new Set(chosen).size === chosen.length && chosen.every(field => supported.includes(field))
  })
}

export function usesMaterialYear(rules) {
  return ['required_facts', 'group_by', 'repeat_key'].some(key => rules[key]?.includes('date.year'))
}

export function materialEditError(draft, sources) {
  const { providers, rules, min_frames: minimum, max_frames: maximum } = draft
  if (providers.length < 1 || providers.length > 4 || new Set(providers).size !== providers.length ||
      sources.length !== providers.length) return 'sources'
  if (sources.some(source => source.id.startsWith('mcp:') && source.source_descriptor?.version !== 'material_mcp_probe.v2')) return 'sources'
  if (!hasCompatibleRules(rules, sources)) return 'rules'
  if (usesMaterialYear(rules)) {
    if (rules.date_precision.some(value => value !== 'exact')) return 'dates'
    const from = Number(draft.year_from)
    const to = Number(draft.year_to)
    const first = draft.first_year === '' || draft.first_year == null ? null : Number(draft.first_year)
    if (!Number.isInteger(from) || !Number.isInteger(to) || from < 1 || to > 9999 || from > to ||
        (first !== null && (!Number.isInteger(first) || first < from || first > to))) return 'years'
  }
  const min = Number(minimum)
  const max = Number(maximum)
  if (!Number.isInteger(min) || !Number.isInteger(max) || min < 1 || max > 6 || min > max) return 'frames'
  return null
}

export function materialEditRequest(task, draft, sources, requestKey) {
  const { provider, providers, mcp_sources, unavailable_mcp_sources, year_from, year_to, first_year, ...current } =
    task.task_config.materials.source
  const { year_from: minimum, year_to: maximum, first_year: first, ...values } = draft
  const descriptors = Object.fromEntries(
    sources.filter(source => source.id.startsWith('mcp:')).map(source => [source.id, source.source_descriptor]),
  )
  const source = {
    ...current,
    ...values,
    min_frames: Number(draft.min_frames),
    max_frames: Number(draft.max_frames),
  }
  if (usesMaterialYear(draft.rules)) {
    source.year_from = Number(minimum)
    source.year_to = Number(maximum)
    if (first != null && first !== '') source.first_year = Number(first)
  }
  if (Object.keys(descriptors).length) source.mcp_sources = descriptors

  return {
    channel_id: task.saas_channel_id || task.channel_id,
    mode: task.mode,
    goal_text: task.goal_text,
    editorial_instructions: task.editorial_instructions,
    schedule_cron: task.schedule_cron,
    timezone: task.timezone,
    max_candidates_per_run: 1,
    autonomy_mode: task.autonomy_mode,
    task_config: {
      materials: {
        source,
        replace_task_id: task.id,
        expected_hash: task.template_hash,
        request_key: requestKey,
      },
    },
  }
}
