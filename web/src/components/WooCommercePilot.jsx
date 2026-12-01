import { useEffect, useRef, useState } from 'react'
import { Link } from 'react-router-dom'
import { api } from '../adapters/apiClient'
import { useI18n } from '../i18n'
import './CommercePilot.css'

function connectionPath(workspaceId) {
  return `/api/workspaces/${encodeURIComponent(workspaceId)}/connectors/woocommerce/connections`
}

function WooCommerceWorkspace({ path, workspaceId, initial }) {
  const { locale } = useI18n()
  const label = (ru, en) => locale === 'ru' ? ru : en
  const [connections, setConnections] = useState(initial)
  const [connectionId, setConnectionId] = useState(initial[0]?.id || '')
  const [products, setProducts] = useState([])
  const [product, setProduct] = useState('')
  const [variants, setVariants] = useState([])
  const [facts, setFacts] = useState(null)
  const [draft, setDraft] = useState(null)
  const [busy, setBusy] = useState(false)
  const [status, setStatus] = useState('')
  const pending = useRef(false)
  const operation = useRef(null)
  const connection = connections.find(item => item.id === connectionId)
  const route = path + '/' + encodeURIComponent(connectionId)

  const run = async action => {
    if (pending.current) return
    pending.current = true
    setBusy(true)
    setStatus('')
    try { await action() } catch (error) {
      setStatus(error.code || label('Не удалось выполнить запрос.', 'The request failed.'))
    } finally {
      pending.current = false
      setBusy(false)
    }
  }

  const chooseConnection = id => {
    setConnectionId(id)
    setProducts([])
    setProduct('')
    setVariants([])
    setFacts(null)
    operation.current = null
  }

  const submitConnection = event => {
    event.preventDefault()
    const form = event.currentTarget
    const values = new FormData(form)
    form.reset()
    run(async () => {
      const connected = await api(path, {
        method: 'POST',
        body: JSON.stringify(Object.fromEntries(values)),
      })
      setConnections(current => [connected, ...current])
      chooseConnection(connected.id)
    })
  }

  const loadProducts = event => {
    event.preventDefault()
    const query = new FormData(event.currentTarget).get('search')
    run(async () => {
      setProducts([])
      setProduct('')
      setVariants([])
      setFacts(null)
      const result = await api(route + '/products?' + new URLSearchParams({ search: query }))
      setProducts(result.items)
      if (!result.items.length) setStatus(label('Товары не найдены.', 'No products found.'))
    })
  }

  const readSelection = async id => {
    setFacts(id ? await api(route + '/selection/' + encodeURIComponent(id)) : null)
  }

  const chooseProduct = id => run(async () => {
    setProduct(id)
    setVariants([])
    setFacts(null)
    if (!id) return
    if (products.find(item => item.id === id)?.type !== 'variable') {
      await readSelection(id)
      return
    }
    const result = await api(route + '/products/' + encodeURIComponent(id) + '/variations')
    setVariants(result.items)
    if (!result.items.length) setStatus(label('Варианты не найдены.', 'No variations found.'))
  })

  const saveDraft = () => run(async () => {
    if (operation.current?.selection !== facts.id) {
      operation.current = { selection: facts.id, key: crypto.randomUUID() }
    }
    const result = await api(route + '/drafts', {
      method: 'POST',
      body: JSON.stringify({ product_id: facts.id, idempotency_key: operation.current.key }),
    })
    const post = result.post_reference?.id
    if (!post || (operation.current.post && operation.current.post !== post)) {
      throw new Error('Unexpected draft reference')
    }
    const repeated = Boolean(operation.current.post)
    operation.current.post = post
    setDraft({ post, photo: result.photo_status, selection: facts.id })
    if (repeated) setStatus(label('Повтор вернул тот же черновик.', 'The retry returned the same draft.'))
  })

  return <section className="connector-detail-section commerce-pilot">
    <h2>WooCommerce</h2>
    {!connection ? <form className="commerce-pilot-fields" onSubmit={submitConnection}>
      <label>{label('HTTPS-адрес магазина', 'Store HTTPS URL')}<input name="store_url" type="url" required maxLength={512} /></label>
      <label>Consumer Key<input name="consumer_key" type="password" autoComplete="off" required maxLength={43} /></label>
      <label>Consumer Secret<input name="consumer_secret" type="password" autoComplete="off" required maxLength={43} /></label>
      <button type="submit" className="btn" disabled={busy}>{label('Подключить с ключом Read', 'Connect with a Read key')}</button>
    </form> : <>
      {connections.length > 1 && <label>{label('Магазин', 'Store')}
        <select value={connectionId} disabled={busy} onChange={event => chooseConnection(event.target.value)}>
          {connections.map(item => <option key={item.id} value={item.id}>{item.store_url}</option>)}
        </select>
      </label>}
      <p>{connection.store_url}</p>
      <form className="commerce-pilot-fields" onSubmit={loadProducts}>
        <label>{label('Поиск товара', 'Search products')}<input name="search" maxLength={100} /></label>
        <button type="submit" className="btn btn-secondary" disabled={busy}>{label('Найти товары', 'Find products')}</button>
      </form>
      {products.length > 0 && <label>{label('Товар', 'Product')}
        <select value={product} disabled={busy} onChange={event => chooseProduct(event.target.value)}>
          <option value="">{label('Выберите товар', 'Choose a product')}</option>
          {products.map(item => <option key={item.id} value={item.id}>{item.name}</option>)}
        </select>
      </label>}
      {variants.length > 0 && <label>{label('Вариант', 'Variation')}
        <select disabled={busy} value={facts?.id || ''} onChange={event => {
          const id = event.target.value
          setFacts(null)
          run(() => readSelection(id))
        }}>
          <option value="">{label('Выберите вариант', 'Choose a variation')}</option>
          {variants.map(item => <option key={item.id} value={item.id}>{item.name}</option>)}
        </select>
      </label>}
      {facts && <div className="commerce-pilot-product">
        <h3>{facts.name}</h3>
        <p>{facts.price?.amount != null ? `${facts.price.amount} ${facts.price.currency}` : label('Цена не указана', 'Price unavailable')}</p>
        <p>{label('Остаток', 'Stock')} · {facts.stock?.quantity ?? label('не указан', 'unavailable')}</p>
        <button type="button" className="btn" disabled={busy} onClick={saveDraft}>
          {draft?.selection === facts.id ? label('Повторить запрос', 'Retry request') : label('Создать черновик', 'Create draft')}
        </button>
      </div>}
      <p>{label('Ключ Read отзывается в WooCommerce. После отзыва обновите список товаров.', 'Revoke the Read key in WooCommerce, then reload the product list.')}</p>
      <button type="button" className="btn btn-secondary" disabled={busy} onClick={() => run(async () => {
        await api(route, { method: 'DELETE' })
        const remaining = connections.filter(item => item.id !== connectionId)
        setConnections(remaining)
        chooseConnection(remaining[0]?.id || '')
      })}>{label('Отключить магазин', 'Disconnect store')}</button>
    </>}
    {draft && <p><Link to={`/workspaces/${encodeURIComponent(workspaceId)}/content/${encodeURIComponent(draft.post)}`}>
      {label('Открыть черновик в редакторе', 'Open draft in editor')}
    </Link> · {draft.post} · {draft.photo === 'imported' ? label('Фото импортировано', 'Photo imported') : label('Фото недоступно', 'Photo unavailable')}</p>}
    <p role="status">{status}</p>
  </section>
}

export default function WooCommercePilot({ workspaceId }) {
  const path = connectionPath(workspaceId)
  const [connections, setConnections] = useState(null)
  useEffect(() => {
    const controller = new AbortController()
    api(path, { signal: controller.signal, cache: 'no-store' }).then(reply => {
      if (!controller.signal.aborted) setConnections(reply.items.filter(item => item.status !== 'revoked'))
    }).catch(() => {})
    return () => controller.abort()
  }, [path])
  return connections && <WooCommerceWorkspace path={path} workspaceId={workspaceId} initial={connections} />
}
