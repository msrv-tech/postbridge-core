import { Fragment } from 'react'
import { useI18n } from '../i18n'
import { MATERIAL_RULES_VERSION, materialFieldLabel, materialRuleLimits } from '../materialSchedule'
import './MaterialSelectionRules.css'

const ruleValues = {
  material_type: ['archival_photo', 'catalogued_object'],
  group_by: ['place_year', 'object'],
  place_policy: ['required', 'optional'],
  date_policy: ['exact_year', 'catalogue_text'],
  repeat_policy: ['edition', 'object'],
}

export default function MaterialSelectionRules({ rules, source, fieldLabels }) {
  const { t } = useI18n()
  const details = rules?.version === MATERIAL_RULES_VERSION
    ? Object.keys(materialRuleLimits).filter(field => Array.isArray(rules[field]) && rules[field].length > 0)
      .map(field => [
        t(`materialSelection.editor.${field}`),
        rules[field].map(value => field === 'date_precision'
          ? t(`materialSelection.editor.precision.${value}`)
          : materialFieldLabel(value, fieldLabels, t)).join(', '),
      ])
    : Object.entries(ruleValues).filter(([field, values]) => values.includes(rules?.[field]))
      .map(([field]) => [t(`materialSelection.rules.${field}`), t(`materialSelection.rules.${field}.${rules[field]}`)])

  const { min_frames: min, max_frames: max } = source || {}
  if (Number.isInteger(min) && Number.isInteger(max) && min > 0 && max >= min) {
    details.push([t('materialSelection.rules.frames'), min === max ? min : `${min}–${max}`])
  }

  if (!details.length) return null

  return <section className="material-selection-rules" aria-label={t('materialSelection.rules.title')}>
    <h4>{t('materialSelection.rules.title')}</h4>
    <dl>
      {details.map(([field, value]) => <Fragment key={field}>
        <dt>{field}</dt>
        <dd>{value}</dd>
      </Fragment>)}
    </dl>
  </section>
}
