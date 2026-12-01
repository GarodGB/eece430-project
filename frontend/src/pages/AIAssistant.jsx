import { useEffect, useRef, useState } from 'react'
import { assistantIntent, engineLabel, prompts, resultMessage } from '../api/assistant'

const actionStyle = 'rounded-lg border border-teal-600 px-3 py-2 text-xs font-bold text-teal-700 hover:bg-teal-50 disabled:opacity-50'
const unknown = 'Unknown'
const toolLabels = {
  search_products: 'Product search', inspect_product: 'Package and pharmacy stock',
  find_alternatives: 'Documented alternatives', compare_packages: 'Package comparison',
  inventory: 'Inventory and reservations', expiry: 'Expiry', forecasts: 'Stock forecasts',
  sales: 'Point-of-sale records', purchase_orders: 'Purchase orders', suppliers: 'Suppliers', insurance: 'Daman claims',
  ranking: 'Ranked pharmacy or catalog records',
}

function ingredientNames(product) {
  return product.ingredients.map(({ name, amount, unit }) => `${name} ${amount} ${unit}`).join(', ') || unknown
}

function Evidence({ url, date, children }) {
  if (!url) return null
  return <a href={url} target="_blank" rel="noreferrer" className="text-teal-800 underline">
    {children}{date && ` (${date})`}
  </a>
}

function IngredientReference({ reference }) {
  return <section className="space-y-2 rounded-xl border border-teal-200 bg-white p-4 text-sm">
    <h3 className="font-bold">External medicine information · {reference.name}</h3>
    <p>{reference.scope}</p>
    <p>{reference.summary}</p>
    <p>{reference.precautions}</p>
    <p>{reference.side_effects}</p>
    {reference.sources.map(source => <p key={source.url}><Evidence url={source.url} date={source.reviewed_on}>{source.label}</Evidence></p>)}
  </section>
}

function ProductCard({ product, focus }) {
  const demo = product.kind === 'demo'
  const missingClinical = focus === 'details' || focus === 'warnings'
    ? ['description', 'uses', 'warnings', 'side_effects'].filter(field => !product[field]) : []
  return <article className="space-y-2 rounded-xl border border-slate-200 bg-white p-4 text-sm">
    <h3 className="font-bold">{product.name} {product.strength}</h3>
    {demo && <p className="font-semibold text-amber-800">Synthetic demo product</p>}
    {focus === 'ingredients' ? <p>Active ingredients and strength · {ingredientNames(product)}</p> :
      focus === 'warnings' ? <>
        {product.warnings && <p>Warnings · {product.warnings}</p>}
        {product.side_effects && <p>Important side effects · {product.side_effects}</p>}
      </> : <>
        {product.description && <p>{product.description}</p>}
        {focus === 'candidate' && <>
          <p>Manufacturer · {product.manufacturer || unknown}</p>
          <p>Active ingredients and strength · {ingredientNames(product)}</p>
          <p>Route · {product.route || unknown} · Release · {product.release || unknown}</p>
        </>}
        {focus === 'details' && <>
          <p>Active ingredients and strength · {ingredientNames(product)}</p>
          <p>Generic name · {product.generic_name || unknown}</p>
          <p>Route · {product.route || unknown} · Release · {product.release || unknown}</p>
          <p>Manufacturer · {product.manufacturer || unknown}</p>
          {product.uses && <p>Uses · {product.uses}</p>}
          {product.warnings && <p>Warnings · {product.warnings}</p>}
          {product.side_effects && <p>Important side effects · {product.side_effects}</p>}
          <p>Prescription in {product.jurisdiction || 'this market'} · {product.prescription === null ? unknown : product.prescription ? 'Required' : 'OTC'}</p>
        </>}
        <p>{product.form || 'Unknown form'} · {product.pack_quantity ? `${product.pack_quantity} ${product.pack_unit}` : product.presentation || 'Pack size unknown'}</p>
        <p>{demo ? 'Synthetic pack price' : 'Published pack price'} · {product.price ? `${product.currency} ${product.price}` : unknown}</p>
        {product.inventory?.status === 'not_carried' ? <p>Confirmed not carried at your pharmacy</p> :
          demo && !product.inventory_linked ? <p>Simulated sellable quantity · {product.simulated_available ?? unknown}</p> : <p>
          {product.inventory_linked
            ? (product.available_to_sell > 0 ? 'In stock at your pharmacy' : 'No sellable stock at your pharmacy')
            : 'Inventory record not linked. Stock availability is unknown.'}
          {product.inventory_linked && ` · Available to sell · ${product.available_to_sell}`}
        </p>}
      </>}
    {missingClinical.length > 0 && <p className="text-slate-600">Unverified product-specific information · {
      missingClinical.map(field => field.replaceAll('_', ' ')).join(', ')
    }</p>}
    {!demo && <div className="flex flex-wrap gap-x-4 gap-y-1 text-xs">
      <Evidence url={product.source_url} date={product.verified_on}>{product.jurisdiction} product source</Evidence>
      <Evidence url={product.label_url} date={product.label_verified_on}>{product.label_jurisdiction} regulatory label</Evidence>
      <Evidence url={product.price_source} date={product.price_date}>Price snapshot</Evidence>
    </div>}
  </article>
}

function Comparison({ result }) {
  const { comparison, verification, evidence, match, exclusion_reasons: exclusions } = result
  const difference = Number(comparison?.difference)
  return <div className="space-y-1 px-2 py-2 text-sm">
    <p className="font-semibold">{verification === 'verified' ? 'Reviewer-approved substitution' :
      verification === 'rejected' ? 'Substitution review rejected' :
        verification === 'demo' ? 'Demo comparison only' : 'Unverified — Pharmacist review required'}</p>
    {match && <p>{match.reason}</p>}
    {match?.evidence_url && <Evidence url={match.evidence_url}>{match.evidence_reference}</Evidence>}
    {exclusions?.length > 0 && <ul className="list-disc pl-5">
      {exclusions.map(reason => <li key={reason}>{reason}</li>)}
    </ul>}
    {comparison?.basis === 'unit' ? <p>
      Different pack sizes ({comparison.reference_quantity} vs {comparison.candidate_quantity} {comparison.unit}).
      {' '}Published unit prices · {comparison.currency} {comparison.reference_unit_price} vs {comparison.candidate_unit_price}
      {' '}per unit. Difference per unit · {comparison.currency} {comparison.difference} ({comparison.percent}%).
    </p> : comparison ? <p>{difference === 0 ? (verification === 'demo' ? 'Same simulated pack price.' : 'Same published pack price.') :
      `${verification === 'demo' ? 'Simulated ' : ''}${difference > 0 ? 'Savings' : 'Higher cost'} per pack · ${comparison.currency} ${comparison.difference.replace(/^-/, '')} (${comparison.percent.replace(/^-/, '')}%)`}</p> :
      result.comparison_reason && <p>{result.comparison_reason}</p>}
    {evidence && <Evidence url={evidence.url} date={evidence.reviewed_on}>{evidence.reference}</Evidence>}
  </div>
}

const candidateCategories = {
  verified: 'Pharmacist-approved substitution',
  unverified: 'Potential alternative — pharmacist review required',
  regulator_lead: 'Regulator-listed lead — formulation and interchangeability unverified',
  packaging: 'Same medicine, different packaging',
  demo: 'Fictional demonstration',
}

function CompactSubstitutions({ result }) {
  return <div className="space-y-2">
    {result.results.map(row => {
      const p = row.product
      const inventory = p.inventory
      const stock = inventory.status === 'unknown' ? 'Inventory availability unknown' :
        inventory.status === 'not_carried' ? 'Confirmed not carried' :
          inventory.sellable_quantity ? `In stock · ${inventory.sellable_quantity} sellable packs` : 'Out of stock'
      return <article key={p.key} className="rounded-lg border border-slate-200 bg-white p-3 text-sm">
        <div className="flex flex-wrap justify-between gap-1">
          <strong>{p.name} {p.strength} · {p.pack_quantity} {p.pack_unit}</strong>
          <strong>{stock}</strong>
        </div>
        <p>{candidateCategories[row.category]}</p>
        <p>{[ingredientNames(p), p.form, p.route, p.release || 'Release type unknown'].filter(Boolean).join(' · ')}</p>
        {inventory.pos_price && <p>Pharmacy POS price {inventory.pos_currency} {inventory.pos_price} per inventory unit</p>}
        {p.price && <p>Published catalog price {p.currency} {p.price} per pack</p>}
        <details className="mt-1">
          <summary className="cursor-pointer font-semibold">Evidence and price comparison</summary>
          {p.manufacturer && <p>{p.manufacturer}</p>}
          <Comparison result={row} />
          <Evidence url={p.source_url} date={p.verified_on}>Catalog source</Evidence>
          <Evidence url={p.price_source} date={p.price_date}>Price publication</Evidence>
        </details>
      </article>
    })}
  </div>
}

function Answer({ action, result }) {
  if (['substitutions', 'inventory_substitutions', 'catalog_research'].includes(action)) {
    return <CompactSubstitutions result={result} />
  }
  const results = result.results || []
  const groups = ['alternatives', 'available'].includes(action) ? [
    ['Pharmacist-approved substitutions', results.filter(row => row.verification === 'verified')],
    ['Potentially comparable products — review required', results.filter(row => row.verification === 'unverified')],
    ['Synthetic demo comparisons', results.filter(row => row.verification === 'demo')],
  ] : [[null, results]]
  return <div className="space-y-3">
    <ProductCard product={result.product} focus={action === 'alternatives' ? 'candidate' : action} />
    {result.candidate && <>
      <ProductCard product={result.candidate} />
      <Comparison result={result} />
    </>}
    {result.results && ['cheaper', 'available'].includes(action) && <p>{resultMessage(action, result)}</p>}
    {action === 'details' && result.results?.length > 0 && <h3 className="font-semibold">Lower-priced catalog matches</h3>}
    {['details', 'cheaper', 'available', 'alternatives'].includes(action) && groups.map(([heading, rows]) =>
      rows.length > 0 && <section key={heading || action} className="space-y-3">
        {heading && <h3 className="font-semibold">{heading}</h3>}
        {rows.map((row) => <div key={row.product.key}>
          <ProductCard product={row.product} focus="candidate" />
          <Comparison result={row} />
        </div>)}
      </section>)}
    {action === 'alternatives' && !result.results.length && <p className="text-sm">
      {result.missing_fields?.length
        ? `Missing comparison information: ${result.missing_fields.map(field => field.replaceAll('_', ' ')).join(', ')}.`
        : 'No active saved relationship meets the comparison criteria.'}
    </p>}
    {['cheaper', 'available', 'alternatives'].includes(action) && result.exclusions?.length > 0 &&
      <details className="rounded-lg border border-slate-200 bg-white p-3 text-sm">
        <summary className="cursor-pointer font-semibold">Why other products were excluded</summary>
        <ul className="mt-2 list-disc space-y-1 pl-5">
          {result.exclusions.map(({ name, reasons }, index) => <li key={`${name}-${index}`}>{name} · {reasons.join(' ')}</li>)}
        </ul>
      </details>}
  </div>
}

function Overview({ overview, busy, inspect, changePage }) {
  return <div className="space-y-2">
    {overview.entries.map(({ product, candidate, candidate_count: count, approved_count: approved,
      missing_fields: missing, ...comparison }) =>
      <article key={`${product.key}:${candidate?.key || ''}`} className="space-y-1 rounded-lg border bg-white p-3 text-sm">
        <h3 className="font-semibold">{product.name} {product.strength}</h3>
        <p>{product.form} · {product.pack_quantity ? `${product.pack_quantity} ${product.pack_unit}` : 'Pack size unknown'}</p>
        {['with_comparisons', 'stocked_comparisons'].includes(overview.mode) && <p>{count} comparison candidates · {approved} pharmacist-approved
          {product.kind === 'sourced' && ` · ${count - approved} unverified`}</p>}
        {overview.mode === 'without_comparisons' && <p>{missing.length
          ? `Missing evidence: ${missing.map(field => field.replaceAll('_', ' ')).join(', ')}.`
          : 'No current saved comparison met the catalog criteria.'}</p>}
        {candidate && <>
          <ProductCard product={candidate} focus="candidate" />
          <Comparison result={comparison} />
        </>}
        <button type="button" className={actionStyle} disabled={busy} onClick={() => inspect(product,
          ['ingredient_search', 'product_search'].includes(overview.mode) ? 'details' : 'alternatives')}>
          {['ingredient_search', 'product_search'].includes(overview.mode) ? 'Inspect package' : 'Inspect candidates'} · {product.name}
        </button>
      </article>)}
    {(overview.page > 1 || overview.has_more) && <nav aria-label="Conversation result pages" className="flex gap-2">
      <button type="button" className={actionStyle} disabled={busy || overview.page === 1} onClick={() => changePage(overview.page - 1)}>Previous results</button>
      <span className="self-center text-xs">Page {overview.page}</span>
      <button type="button" className={actionStyle} disabled={busy || !overview.has_more} onClick={() => changePage(overview.page + 1)}>Next results</button>
    </nav>}
  </div>
}

export default function AIAssistant({ api }) {
  const [kind, setKind] = useState('sourced')
  const [catalogMode, setCatalogMode] = useState('stocked')
  const [query, setQuery] = useState('')
  const [page, setPage] = useState(1)
  const [search, setSearch] = useState(null)
  const [searchError, setSearchError] = useState('')
  const [selected, setSelected] = useState(null)
  const [chatContext, setChatContext] = useState({})
  const [picking, setPicking] = useState(false)
  const [pendingAction, setPendingAction] = useState(null)
  const [pendingQuestion, setPendingQuestion] = useState('')
  const [input, setInput] = useState('')
  const [messages, setMessages] = useState([])
  const [busy, setBusy] = useState(false)
  const [ready, setReady] = useState(false)
  const [historyError, setHistoryError] = useState('')
  const [restoring, setRestoring] = useState(false)
  const record = useRef(null)
  const writes = useRef(Promise.resolve())
  const savedSnapshot = useRef('')
  const active = useRef(null)
  const log = useRef(null)

  useEffect(() => {
    const controller = new AbortController()
    api.activeConversation(controller.signal).then(reply => {
      if (controller.signal.aborted) return
      record.current = reply
      const snapshot = reply.state
      if (snapshot.messages) {
        setMessages(snapshot.messages)
        setKind(snapshot.kind)
        setSelected(snapshot.selected || null)
        setChatContext(snapshot.chatContext || {})
        setPicking(Boolean(snapshot.picking))
        setPendingAction(snapshot.pendingAction || null)
        setPendingQuestion(snapshot.pendingQuestion || '')
      }
      savedSnapshot.current = JSON.stringify({
        kind: snapshot.kind || 'sourced', selected: snapshot.selected || null,
        chatContext: snapshot.chatContext || {}, picking: Boolean(snapshot.picking),
        pendingAction: snapshot.pendingAction || null, pendingQuestion: snapshot.pendingQuestion || '',
        messages: snapshot.messages || [],
      })
      setReady(true)
    }).catch(error => {
      if (!controller.signal.aborted) setHistoryError(error.message)
    })
    return () => controller.abort()
  }, [api])

  useEffect(() => {
    if (!ready || restoring) return
    const snapshot = { kind, selected, chatContext, picking, pendingAction, pendingQuestion, messages: messages.slice(-80) }
    // A response can contain rich package cards. Keep the newest useful history within the server limit.
    while (snapshot.messages.length > 2 && new TextEncoder().encode(JSON.stringify(snapshot)).length > 550000) {
      snapshot.messages.shift()
    }
    const serialized = JSON.stringify(snapshot)
    if (serialized === savedSnapshot.current) return
    savedSnapshot.current = serialized
    writes.current = writes.current.then(async () => {
      if (!record.current?.id) record.current = await api.createConversation()
      const result = await api.saveConversation(record.current.id, record.current.version, snapshot)
      record.current = { ...record.current, ...result }
      setHistoryError('')
    }).catch(error => setHistoryError(error.message))
  }, [api, ready, restoring, kind, selected, chatContext, picking, pendingAction, pendingQuestion, messages])

  useEffect(() => {
    const controller = new AbortController()
    const timer = setTimeout(async () => {
      try {
        const result = await api.catalog(kind, query, page, controller.signal,
          query.trim() && catalogMode === 'stocked' ? 'all' : catalogMode)
        if (!controller.signal.aborted) {
          setSearch(result)
          setSearchError('')
        }
      } catch (error) {
        if (!controller.signal.aborted) setSearchError(error.message)
      }
    }, 180)
    return () => {
      clearTimeout(timer)
      controller.abort()
    }
  }, [api, kind, query, page, catalogMode])

  useEffect(() => () => active.current?.abort(), [])
  useEffect(() => {
    if (log.current) log.current.scrollTop = log.current.scrollHeight
  }, [messages, busy])

  function say(text) {
    setMessages((previous) => [...previous, { text }])
  }

  function changeSearch(value) {
    if (value === query && page === 1) return
    setSearch(null)
    setSearchError('')
    setPage(1)
    setQuery(value)
  }

  async function reset(nextKind) {
    active.current?.abort()
    active.current = null
    setRestoring(true)
    try {
      await writes.current
      record.current = await api.createConversation()
    } catch (error) {
      setHistoryError(error.message)
      setRestoring(false)
      return
    }
    setHistoryError('')
    setBusy(false)
    setSelected(null)
    setChatContext({})
    setPicking(false)
    setPendingAction(null)
    setPendingQuestion('')
    setMessages([])
    setInput('')
    if (nextKind !== kind) {
      setSearch(null)
      setSearchError('')
    }
    changeSearch('')
    setKind(nextKind)
    setRestoring(false)
  }

  async function ask(action, text, product = selected, other) {
    if (text) setMessages((previous) => [...previous, { text, user: true }])
    if (!product) {
      setPendingAction(action)
      say('Search for a medicine and select the exact package.')
      return
    }
    if (action === 'compare' && !other) {
      setPicking(true)
      say('Select a second package from the catalog to compare prices.')
      return
    }
    setPicking(false)
    active.current?.abort()
    const controller = new AbortController()
    active.current = controller
    setBusy(true)
    try {
      const result = await api.catalogProduct(product.key, action, other, controller.signal)
      if (!controller.signal.aborted) {
        if (result.candidate) {
          setChatContext({ selected_key: product.key, alternative_key: result.candidate.key,
            focused_key: result.candidate.key })
        } else if (action === 'cheaper') {
          const otherKey = result.results?.length === 1 ? result.results[0].product.key : ''
          setChatContext({ selected_key: product.key, alternative_key: otherKey, focused_key: otherKey || product.key })
        }
        setMessages((previous) => [...previous, { action, result }])
      }
    } catch (error) {
      if (!controller.signal.aborted) say(error.message)
    } finally {
      if (!controller.signal.aborted) setBusy(false)
    }
  }

  function choose(product) {
    if (picking) {
      void ask('compare', `Compare with ${product.name}`, selected, product.key)
      return
    }
    setSelected(product)
    setChatContext({ selected_key: product.key })
    setPendingAction(null)
    if (pendingQuestion) {
      setPendingQuestion('')
      void askChat(pendingQuestion, { selected_key: product.key, conversation: chatContext.conversation })
    } else {
      void ask(pendingAction || 'details', `Selected ${product.name}`, product)
    }
  }

  function send(event) {
    event.preventDefault()
    submitMessage(input.trim())
  }

  function submitMessage(text) {
    if (!text || busy || !ready || restoring) return
    setInput('')
    setMessages(previous => [...previous, { text, user: true }])
    void askChat(text, { ...chatContext, selected_key: selected?.key || chatContext.selected_key })
  }

  async function askChat(text, context, replaceIndex) {
    setPendingQuestion('')
    const controller = new AbortController()
    active.current?.abort()
    active.current = controller
    setBusy(true)
    try {
      const reply = await api.assistantChat(text, kind, {
        ...context, substitution_scope: true, grounded_tools: true,
        ...(record.current?.id && { conversation_id: record.current.id }),
      }, controller.signal)
      if (controller.signal.aborted) return
      if (reply.context || reply.conversation) {
        setChatContext(previous => ({ ...(reply.context || previous), conversation: reply.conversation }))
      }
      if (reply.result?.product && reply.result.product.key === reply.selected_key) setSelected(reply.result.product)
      if (reply.context?.selected_key === '' && reply.choices) setSelected(null)
      setPicking(Boolean(reply.pick_comparison))
      if (reply.choices) setPendingQuestion(text)
      const message = {
        text: reply.answer, action: reply.action, result: reply.result, choices: reply.choices,
        engine: reply.engine, tools: reply.tools, overview: reply.overview, question: text, context,
        providerReason: reply.provider_reason, providerTrace: reply.provider_trace,
        reference: reply.reference,
      }
      setMessages(previous => replaceIndex === undefined ? [...previous, message]
        : previous.map((entry, index) => index === replaceIndex ? message : entry))
    } catch (error) {
      if (controller.signal.aborted) return
      const action = assistantIntent(text)
      if (action && error.status !== 401) {
        say('Conversational lookup is unavailable. Using the guided catalog.')
        void ask(action)
      } else {
        say(error.message)
      }
    } finally {
      if (!controller.signal.aborted) setBusy(false)
    }
  }

  return <div className="space-y-4 text-[#142440]">
    <header className="flex flex-wrap items-center justify-between gap-3">
      <h1 className="text-2xl font-bold sm:text-3xl">Pharmacist Assistant</h1>
      <button type="button" className={actionStyle} disabled={!ready || restoring} onClick={() => reset(kind)}>New conversation</button>
    </header>
    <div className="grid gap-4 lg:grid-cols-[minmax(245px,300px)_minmax(0,1fr)]">
      <aside className="space-y-3 rounded-2xl border border-slate-200 bg-white p-4">
        <h2 className="font-semibold">Find medicine alternatives</h2>
        <label className="block text-sm font-semibold" htmlFor="assistant-catalog-kind">Catalog</label>
        <select id="assistant-catalog-kind" value={kind} disabled={!ready || restoring} onChange={event => reset(event.target.value)}
          className="w-full rounded-lg border border-slate-300 p-2 text-sm">
          <option value="sourced">Sourced medicines</option>
          <option value="demo">Synthetic demonstration</option>
        </select>
        <label className="block text-sm font-semibold" htmlFor="assistant-catalog-mode">Browse</label>
        <select id="assistant-catalog-mode" value={catalogMode}
          onChange={event => { setCatalogMode(event.target.value); setPage(1); setSearch(null) }}
          className="w-full rounded-lg border border-slate-300 p-2 text-sm">
          <option value="stocked">Medicines with stocked alternatives</option>
          <option value="documented">Medicines with documented alternatives</option>
          <option value="all">All catalog medicines</option>
          <option value="inventory">Linked pharmacy inventory</option>
        </select>
        {kind === 'demo' && <p className="rounded-lg bg-amber-50 p-2 text-xs text-amber-900">
          Fictional medicines, prices, and stock for the university demonstration.
        </p>}
        {kind === 'demo' && <button type="button" className={actionStyle} disabled={busy || !ready || restoring}
          onClick={() => submitMessage('What do we have instead of Demo ADOL?')}>
          Find alternatives to Demo ADOL
        </button>}
        <label className="block text-sm font-semibold" htmlFor="assistant-search">{picking ? 'Find a second package' : 'Find a medicine'}</label>
        <input id="assistant-search" value={query} maxLength={120} onChange={event => changeSearch(event.target.value)}
          placeholder="Product, ingredient, or strength" className="w-full rounded-lg border border-slate-300 p-2 text-sm" />
        {searchError ? <p role="alert" className="text-sm text-rose-700">{searchError}</p> :
          !search ? <p role="status" className="text-sm text-slate-600">Searching…</p> :
          search.results.length === 0 ? <div className="space-y-2 text-sm text-slate-600"><p>{
            catalogMode === 'stocked' && !query
              ? 'No medicines in this catalog have alternatives in stock yet. Search for a requested medicine or browse documented alternatives.'
              : 'No matching products.'
          }</p>
            {kind === 'sourced' && catalogMode === 'stocked' && !query &&
              <button type="button" className={actionStyle} disabled={busy || !ready || restoring} onClick={() => reset('demo')}>
                Switch to the Synthetic demonstration
              </button>}
          </div> :
          <ul className="max-h-[400px] divide-y divide-slate-100 overflow-y-auto">
            {search.results.map(product => <li key={product.key}>
              <button type="button" disabled={busy || (picking && selected?.key === product.key)}
                aria-pressed={selected?.key === product.key}
                onClick={() => choose(product)}
                className="w-full rounded-lg p-2 text-left text-sm hover:bg-teal-50 aria-pressed:bg-teal-50 disabled:opacity-50">
                <span className="block font-semibold">{product.name} {product.strength}</span>
                <span className="text-xs text-slate-600">{product.form}{product.pack_quantity ? ` · ${product.pack_quantity} ${product.pack_unit}` : ''}</span>
                <span className="block text-xs text-slate-600">{product.inventory?.status === 'in_stock'
                  ? `${product.inventory.sellable_quantity} sellable` : product.inventory?.status === 'out_of_stock'
                    ? 'Out of stock' : product.inventory?.status === 'not_carried' ? 'Not carried' : 'Inventory availability unknown'}</span>
              </button>
            </li>)}
          </ul>}
        {(page > 1 || search?.has_more) && <nav aria-label="Catalog pages" className="flex gap-2">
          <button type="button" className={actionStyle} disabled={page === 1} onClick={() => { setSearch(null); setPage(page - 1) }}>Previous</button>
          <button type="button" className={actionStyle} disabled={!search?.has_more} onClick={() => { setSearch(null); setPage(page + 1) }}>Next</button>
        </nav>}
      </aside>
      <section className="flex min-w-0 flex-col rounded-2xl border border-slate-200 bg-white">
        <div className="border-b border-slate-200 p-4">
          <p className="mb-3 text-sm font-semibold">{selected ? `${selected.name} ${selected.strength}` : 'Select an exact medicine package'}</p>
          <div className="flex flex-wrap gap-2">
            {prompts.map(([action, label]) => <button key={action} type="button" disabled={busy}
              className={actionStyle} onClick={() => ask(action, label)}>{label}</button>)}
          </div>
        </div>
        {historyError && <p role="alert" className="px-4 py-2 text-sm text-rose-700">Conversation history · {historyError}</p>}
        <div ref={log} role="log" aria-label="Conversation" className="h-[450px] space-y-3 overflow-y-auto bg-slate-50 p-4">
          {!messages.length && <p className="text-sm text-slate-600">Ask which medicines have comparison candidates, or choose a package to see its details.</p>}
          {messages.map((message, index) => <div key={index} className="space-y-2">
            {message.text && <p className={`max-w-fit whitespace-pre-line rounded-xl px-3 py-2 text-sm ${message.user ? 'ml-auto bg-teal-800 text-white' : 'bg-white'}`}>{message.text}</p>}
            {message.engine && <p className="px-2 text-xs text-slate-600">
              {engineLabel(message.engine, message.providerReason)}
            </p>}
            {message.tools?.length > 0 && <p className="px-2 text-xs text-slate-600">
              Data queried · {message.tools.map(tool => toolLabels[tool] || tool).join(', ')}
            </p>}
            {message.choices?.map(product => <button key={product.key} type="button" className={actionStyle}
              disabled={busy} onClick={() => choose(product)}>
              {product.name} {product.strength} · {product.form} · {product.pack_quantity} {product.pack_unit}
            </button>)}
            {message.result && <Answer action={message.action} result={message.result} />}
            {message.reference && <IngredientReference reference={message.reference} />}
            {message.overview && <Overview overview={message.overview} busy={busy}
              inspect={(product, action) => {
                setPendingQuestion('')
                setPendingAction(null)
                setSelected(product)
                setChatContext({ selected_key: product.key })
                void ask(action, `Inspect ${product.name}`, product)
              }}
              changePage={nextPage => void askChat(message.question, { ...message.context, page: nextPage }, index)} />}
          </div>)}
          {busy && <p role="status" className="text-sm text-slate-600">Looking up catalog information…</p>}
        </div>
        <form onSubmit={send} className="flex gap-2 p-4">
          <input aria-label="Ask the Pharmacist Assistant" value={input} onChange={event => setInput(event.target.value)}
            maxLength={400} placeholder="Ask about warnings or cheaper alternatives"
            className="min-w-0 flex-1 rounded-lg border border-slate-300 p-2 text-sm" />
          <button className="rounded-lg bg-teal-800 px-4 text-sm font-bold text-white disabled:opacity-50" disabled={!ready || restoring || busy || !input.trim()}>Send</button>
        </form>
      </section>
    </div>
  </div>
}
