import { useEffect, useMemo, useState } from 'react'
import { Link, useSearchParams } from 'react-router-dom'
import { canManageWorkspaceBilling, preferredWorkspaceId, rememberWorkspace } from '../adapters/workspace'
import PublicLayout from '../components/PublicLayout'
import { useAuth } from '../useAuth'
import { reachMetrikaGoal } from '../metrika'
import { useI18n } from '../i18n'
import { getBillingCatalog } from '../adapters/billing'
import { getPublicMarket } from '../branding'

function getPlans(t) {
  return [
  {
    code: 'free',
    name: 'Free',
    price: '0 ₽',
    priceUsd: '$0',
    priceStars: null,
    period: t('pricing.period.forever'),
    description: t('pricing.free.description'),
    bridgeLimit: 1,
    features: [
      t('pricing.free.feature.aiDrafts'),
      t('pricing.free.feature.noAiAdaptation'),
      t('pricing.free.feature.postLimit'),
      t('pricing.free.feature.xCredits'),
      t('pricing.free.feature.import'),
    ],
  },
  {
    code: 'pro',
    name: 'Pro',
    price: '1 990 ₽',
    priceUsd: '$19',
    priceStars: 1109,
    period: t('pricing.period.month'),
    description: t('pricing.pro.description'),
    featured: true,
    bridgeLimit: 3,
    features: [
      t('pricing.pro.feature.aiBudget'),
      t('pricing.pro.feature.aiAdaptation'),
      t('pricing.pro.feature.unlimitedPosts'),
      t('pricing.pro.feature.xCredits'),
      t('pricing.feature.importIncluded'),
    ],
  },
  {
    code: 'agency',
    name: 'Agency',
    price: '5 990 ₽',
    priceUsd: '$59',
    priceStars: 3330,
    period: t('pricing.period.month'),
    description: t('pricing.agency.description'),
    bridgeLimit: 10,
    features: [
      t('pricing.agency.feature.aiBudget'),
      t('pricing.agency.feature.aiAdaptation'),
      t('pricing.pro.feature.unlimitedPosts'),
      t('pricing.agency.feature.xCredits'),
      t('pricing.feature.importIncluded'),
    ],
  },
]
}

function getOneTimeProducts(t) {
  return [
  {
    name: t('pricing.oneTime.import.name'),
    description: t('pricing.oneTime.import.description'),
    priceRub: 500,
    priceUsd: '$5',
    priceStars: 280,
  },
]
}

function getPricingRegion() {
  return getPublicMarket()
}

function formatPlanPrice(plan, pricingRegion) {
  if (pricingRegion !== 'io') return plan.price
  return plan.priceUsd
}

function renderPlanSecondaryPrice(t, plan, pricingRegion) {
  if (pricingRegion === 'io') {
    return plan.priceStars != null ? t('pricing.starsAlternative', { stars: plan.priceStars }) : null
  }
  if (plan.priceStars != null) {
    return t('pricing.starsAlternative', { stars: plan.priceStars })
  }
  return null
}

function renderOneTimeSecondaryPrice(t, product, pricingRegion) {
  if (pricingRegion === 'io') {
    return `${product.priceStars} ⭐`
  }
  return `/ ${product.priceStars} ⭐`
}

function getComparisonRows(t, plans) {
  return [
    [t('billing.syncBridges.title'), ...plans.map((plan) => plan.bridgeLimit)],
    [t('pricing.compare.posts'), t('pricing.compare.upTo20'), t('pricing.compare.unlimited'), t('pricing.compare.unlimited')],
    [t('pricing.compare.xCredits'), '10', '600', '2400'],
    [t('pricing.compare.aiContent'), t('pricing.compare.minimal'), t('pricing.compare.needed'), t('pricing.compare.triplePro')],
    [t('pricing.compare.aiAdaptation'), t('common.no'), t('common.yes'), t('common.yes')],
    [t('pricing.compare.import'), t('pricing.compare.importFreeOneTime'), t('pricing.compare.included'), t('pricing.compare.included')],
    [t('pricing.compare.analytics'), t('common.no'), t('pricing.compare.basic'), t('common.yes')],
  ]
}

export default function Pricing() {
  const { t } = useI18n()
  const { user } = useAuth()
  const [query] = useSearchParams()
  const accountId = user?.user_id || user?.id || ''
  const [selection, setSelection] = useState(null)
  // Keep this tab's billing target when another tab changes the saved preference.
  const initialWorkspaceId = useMemo(() => preferredWorkspaceId(user, query.get('workspace')), [accountId, query])
  const selectedWorkspaceId = selection?.accountId === accountId ? selection.id : ''
  const workspaceId = preferredWorkspaceId(user, selectedWorkspaceId || initialWorkspaceId)
  const canManageBilling = canManageWorkspaceBilling(user, workspaceId)
  const [catalog, setCatalog] = useState(null)
  const pricingRegion = catalog?.market || getPricingRegion()
  useEffect(() => { let active = true; getBillingCatalog().then((value) => { if (active) setCatalog(value) }).catch(() => {}); return () => { active = false } }, [])
  const prices = new Map((catalog?.items || []).map((item) => [item.code, item]))
  const plans = getPlans(t).map((plan) => ({ ...plan, priceUsd: prices.has(plan.code) ? `$${prices.get(plan.code).price_usd_minor / 100}` : plan.priceUsd }))
  const oneTimeProducts = getOneTimeProducts(t).map((product) => ({ ...product, priceUsd: prices.has('migration_one_channel') ? `$${prices.get('migration_one_channel').price_usd_minor / 100}` : product.priceUsd }))
  const comparisonRows = getComparisonRows(t, plans)
  useEffect(() => {
    reachMetrikaGoal('pricing_view')
  }, [])
  const planActionUrl = (plan) =>
    workspaceId
      ? `/workspaces/${encodeURIComponent(workspaceId)}/settings${canManageBilling ? `?billing=change-plan&plan=${encodeURIComponent(plan.code)}` : ''}`
      : `/login?plan=${encodeURIComponent(plan.code)}`

  return (
    <PublicLayout>
      <section className="section">
        <div className="container">
          <div className="section-heading section-heading-center">
            <span className="eyebrow">{t('common.pricing')}</span>
            <h1 className="hero-title hero-title-small">{t('pricing.hero.title')}</h1>
            <p className="hero-text hero-text-centered">
              {t('pricing.hero.text')}
            </p>
          </div>

          {workspaceId && <div className="pricing-workspace">
            <label htmlFor="pricing-workspace">{t('workspace.billingTarget')}</label>
            <select id="pricing-workspace" value={workspaceId} onChange={(event) => { setSelection({ accountId, id: event.target.value }); rememberWorkspace(user, event.target.value) }}>
              {user.workspaces.map((workspace) => <option key={workspace.id} value={workspace.id}>{workspace.name}</option>)}
            </select>
            <p className="muted">{t('workspace.independentBilling')}</p>
            {!canManageBilling && <p className="muted">{t('workspace.billingReadOnly')}</p>}
          </div>}
          <div className="pricing-grid">
            {plans.map((plan) => (
              <article
                key={plan.name}
                className={plan.featured ? 'card pricing-card pricing-card-featured' : 'card pricing-card'}
              >
                <div className="pricing-head">
                  <div>
                    <h2>{plan.name}</h2>
                    <p>{plan.description}</p>
                  </div>
                  {plan.featured && <span className="badge badge-running">{t('pricing.recommended')}</span>}
                </div>
                <div className="pricing-price">
                  <strong className="pricing-price-line">
                    {formatPlanPrice(plan, pricingRegion)}
                  </strong>
                  {renderPlanSecondaryPrice(t, plan, pricingRegion) && (
                    <span className="pricing-stars">{renderPlanSecondaryPrice(t, plan, pricingRegion)}</span>
                  )}
                  <span>{pricingRegion === 'io' && plan.code !== 'free' ? t('billing.lava.period') : plan.period}</span>
                </div>
                <ul className="check-list">
                  <li>{t('billing.syncBridges.limit', { limit: plan.bridgeLimit })}</li>
                  {plan.features.map((feature) => (
                    <li key={feature}>{feature}</li>
                  ))}
                </ul>
                <Link
                  to={planActionUrl(plan)}
                  className={plan.featured ? 'btn' : 'btn btn-secondary'}
                  onClick={() =>
                    reachMetrikaGoal('plan_selected', {
                      plan: plan.code,
                      source: 'pricing',
                      paid: plan.priceStars != null,
                    })
                  }
                >
                  {workspaceId && !canManageBilling ? t('workspace.viewSettings') : plan.name === 'Free' ? t('pricing.actions.startFree') : t('pricing.actions.choosePlan')}
                </Link>
              </article>
            ))}
          </div>
        </div>
      </section>

      <section className="section section-muted">
        <div className="container">
          <div className="section-heading section-heading-center">
            <span className="eyebrow">{t('pricing.oneTime.eyebrow')}</span>
            <h2>{t('pricing.oneTime.title')}</h2>
            <p className="hero-text hero-text-centered">
              {t('pricing.oneTime.text')}
            </p>
          </div>
          <div className="one-time-grid">
            {oneTimeProducts.map((product) => (
              <article key={product.name} className="card one-time-card">
                <div className="one-time-card-body">
                  <div>
                    <h2 className="one-time-title">{product.name}</h2>
                    <p className="one-time-desc">{product.description}</p>
                  </div>
                  <div className="one-time-price">
                    <strong>{pricingRegion === 'io' ? product.priceUsd : `${product.priceRub} ₽`}</strong>
                    <span className="muted">{renderOneTimeSecondaryPrice(t, product, pricingRegion)}</span>
                    <span className="one-time-period">{t('pricing.oneTime.import.period')}</span>
                  </div>
                </div>
                <Link
                  to="/login"
                  className="btn btn-secondary"
                  onClick={() => reachMetrikaGoal('one_time_product_selected', { product: product.name })}
                >
                  {t('pricing.oneTime.action')}
                </Link>
              </article>
            ))}
          </div>
        </div>
      </section>

      <section className="section">
        <div className="container">
          <div className="section-heading">
            <span className="eyebrow">{t('pricing.compare.eyebrow')}</span>
            <h2>{t('pricing.compare.title')}</h2>
            <p className="section-copy">
              {t('pricing.compare.text')}
            </p>
          </div>

          <div className="table-card">
            <table className="comparison-table">
              <thead>
                <tr>
                  <th>{t('pricing.compare.capability')}</th>
                  <th>Free</th>
                  <th>Pro</th>
                  <th>Agency</th>
                </tr>
              </thead>
              <tbody>
                {comparisonRows.map(([label, free, pro, agency]) => (
                  <tr key={label}>
                    <td>{label}</td>
                    <td>{free}</td>
                    <td>{pro}</td>
                    <td>{agency}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </div>
      </section>

      <section className="section">
        <div className="container cta-card">
          <div>
            <span className="eyebrow">{t('pricing.important.eyebrow')}</span>
            <h2>
              {t('pricing.important.title')}
            </h2>
            <p className="section-copy">
              {t('pricing.important.text')}
            </p>
          </div>
          <div className="hero-actions">
            <Link
              to="/login"
              className="btn"
              onClick={() => reachMetrikaGoal('launch_clicked', { source: 'pricing_bottom' })}
            >
              {t('pricing.important.action')}
            </Link>
          </div>
        </div>
      </section>
    </PublicLayout>
  )
}
