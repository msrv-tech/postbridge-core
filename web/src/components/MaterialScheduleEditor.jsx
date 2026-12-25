import { useRef, useState } from 'react'
import { useI18n } from '../i18n'
import {
  MATERIAL_RULES_VERSION, legacyMaterialFirstQuery, materialEditError, materialEditRequest, materialFieldLabel,
  materialRuleChoices, materialRuleLimits, materialSourceIds, usesMaterialYear,
} from '../materialSchedule'
import './MaterialSelectionRules.css'

function OrderedOptions({ title, labels, values, available, max, locked, ordered = true, onChange }) {
  const { t } = useI18n()
  const [next, setNext] = useState('')
  const remaining = available.filter(id => !values.includes(id))
  const candidate = remaining.includes(next) ? next : ''

  function move(index, offset) {
    const changed = [...values]
    const other = index + offset
    const previous = changed[other]
    changed[other] = changed[index]
    changed[index] = previous
    onChange(changed)
  }

  function append() {
    onChange([...values, candidate])
    setNext('')
  }

  return <fieldset className="material-editor-options" disabled={locked}>
    <legend>{title}</legend>
    {values.length > 0 && <ol>
      {values.map((id, index) => {
        const label = labels(id)
        return <li key={id}>
          <span>{label}</span>
          <div className="material-editor-actions">
            {ordered && <>
              <button type="button" className="btn btn-small btn-secondary" disabled={index === 0}
                aria-label={t('materialSelection.editor.moveUp', { label })} onClick={() => move(index, -1)}>↑</button>
              <button type="button" className="btn btn-small btn-secondary" disabled={index === values.length - 1}
                aria-label={t('materialSelection.editor.moveDown', { label })} onClick={() => move(index, 1)}>↓</button>
            </>}
            <button type="button" className="btn btn-small btn-secondary"
              aria-label={t('materialSelection.editor.remove', { label })}
              onClick={() => onChange(values.filter(value => value !== id))}>{t('materialSelection.editor.removeAction')}</button>
          </div>
        </li>
      })}
    </ol>}
    {remaining.length > 0 && values.length < max && <div className="material-editor-actions">
      <select className="form-control" aria-label={title} value={candidate}
        onChange={event => setNext(event.target.value)}>
        <option value="">{t('materialSelection.editor.choose')}</option>
        {remaining.map(id => <option key={id} value={id}>{labels(id)}</option>)}
      </select>
      <button type="button" className="btn btn-small btn-secondary" disabled={!candidate}
        onClick={append}>{t('materialSelection.editor.add')}</button>
    </div>}
  </fieldset>
}

export default function MaterialScheduleEditor({ task, initialRules, capabilities, refreshing, save, reload, close }) {
  const { t } = useI18n()
  const source = task.task_config.materials.source
  const migrating = (task.effective_material_rules || source.rules)?.version !== MATERIAL_RULES_VERSION
  const firstQuery = legacyMaterialFirstQuery(source, migrating)
  const [draft, setDraft] = useState(() => ({
    providers: materialSourceIds(source),
    min_frames: source.min_frames,
    max_frames: source.max_frames,
    year_from: source.year_from ?? 1,
    year_to: source.year_to ?? 9999,
    first_year: source.first_year ?? '',
    rules: initialRules,
  }))
  const [saving, setSaving] = useState(false)
  const [saveError, setSaveError] = useState(null)
  const attempt = useRef(null)
  const fieldLabel = key => materialFieldLabel(key, capabilities.field_labels, t)
  const sources = capabilities.sources
  const chosen = draft.providers.map(id => sources.find(entry => entry.id === id)).filter(Boolean)
  const error = Array.from(firstQuery).length > 120 ? 'firstQueryLimit' : materialEditError(draft, chosen)
  const blocked = saving || refreshing || saveError === 'conflict' || saveError === 'access'

  function change(updated) {
    if (saveError === 'retry') setSaveError(null)
    setDraft(current => ({ ...current, ...updated }))
  }

  async function submit(event) {
    event.preventDefault()
    if (blocked || error) return
    const body = materialEditRequest(task, draft, chosen)
    const serialized = JSON.stringify(body)
    if (saveError === 'retry' && attempt.current !== serialized) {
      setSaveError('conflict')
      return
    }
    attempt.current = serialized
    setSaving(true)
    setSaveError(null)
    try {
      await save(body)
      close()
    } catch (failure) {
      if ([401, 403, 404].includes(failure.status)) setSaveError('access')
      else if ([409, 422].includes(failure.status)) setSaveError('conflict')
      else setSaveError('retry')
    } finally {
      setSaving(false)
    }
  }

  return <form className="material-schedule-editor" onSubmit={submit}
    aria-label={t('materialSelection.editor.title')}>
    {migrating && <p>{t('materialSelection.editor.migration')}</p>}
    <OrderedOptions title={t('materialSelection.mcp.order')} values={draft.providers}
      available={sources.map(source => source.id)} max={4} locked={blocked}
      labels={id => sources.find(source => source.id === id)?.name || t('materialSelection.editor.unknownSource')}
      onChange={providers => change({ providers })} />
    {Object.entries(materialRuleLimits).map(([field, { max }]) => (
      <OrderedOptions key={field} title={t(`materialSelection.editor.${field}`)} values={draft.rules[field] || []}
        ordered={field === 'group_by' || field === 'repeat_key'}
        available={materialRuleChoices(field, chosen)} max={max} locked={blocked}
        labels={field === 'date_precision' ? value => t(`materialSelection.editor.precision.${value}`) : fieldLabel}
        onChange={values => change({ rules: { ...draft.rules, [field]: values } })} />
    ))}
    {usesMaterialYear(draft.rules) && <div className="material-editor-numeric">
      {['year_from', 'year_to', ...(source.first_topic ? ['first_year'] : [])].map(key => (
        <label key={key}>
          {t(`materialSelection.mcp.binding.${key}`)}
          <input type="number" min="1" max="9999" className="form-control" disabled={blocked}
            required={key !== 'first_year'} value={draft[key]}
            onChange={event => change({ [key]: event.target.value })} />
        </label>
      ))}
    </div>}
    {!usesMaterialYear(draft.rules) && usesMaterialYear(initialRules) &&
      (source.year_from > 1 || source.year_to < 9999 || source.first_year) &&
      <p>{t('materialSelection.editor.yearsCleared')}</p>}
    <div className="material-editor-numeric">
      {['min_frames', 'max_frames'].map(key => (
        <label key={key}>
          {t(`materialSelection.editor.${key}`)}
          <input type="number" min="1" max="6" required className="form-control" disabled={blocked}
            value={draft[key] ?? ''} onChange={event => change({ [key]: event.target.value })} />
        </label>
      ))}
    </div>
    {refreshing && <p role="status">{t('common.loading')}</p>}
    {!refreshing && (saveError || error) && <p role="alert">{t(`materialSelection.editor.${saveError || error}`)}</p>}
    <div className="material-editor-actions">
      <button type="submit" className="btn" disabled={blocked || Boolean(error)}>
        {t(saving ? 'common.savingShort' : 'common.save')}
      </button>
      {saveError === 'conflict' && <button type="button" className="btn btn-secondary" onClick={reload}>
        {t('materialSelection.editor.reload')}
      </button>}
      <button type="button" className="btn btn-secondary" disabled={saving} onClick={close}>{t('common.cancel')}</button>
    </div>
  </form>
}
