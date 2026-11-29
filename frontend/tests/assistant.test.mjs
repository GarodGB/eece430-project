import assert from 'node:assert/strict'
import { test } from 'node:test'

import { assistantIntent, prompts, resultMessage } from '../src/api/assistant.js'
import { createApi } from '../src/api/client.js'

test('guided prompts and natural alternatives select the correct catalog actions', () => {
  for (const [action, prompt] of prompts) assert.equal(assistantIntent(prompt), action)
  assert.equal(assistantIntent('What are the side effects?'), 'warnings')
  assert.equal(assistantIntent('Any lower-cost options?'), 'cheaper')
  assert.equal(assistantIntent('Do we have stock?'), 'available')
  assert.equal(assistantIntent('Prostafine'), null)
})

test('assistant forwards authentication, product IDs, catalog mode, query, and abort signals', async (t) => {
  const requests = []
  t.mock.method(globalThis, 'fetch', async (path, options) => {
    requests.push({ path, ...options })
    return Response.json({ results: [] })
  })
  const api = createApi('pharmacist-token', () => assert.fail('Unexpected session expiry'))
  const { signal } = new AbortController()
  await api.catalog('demo', 'Asterol & variants', 2, signal)
  await api.catalogProduct('demo-asterol-standard', 'compare', 'demo-asterol-value', signal)
  await api.catalogProduct('demo-asterol-standard', 'warnings', undefined, signal)
  assert.deepEqual(requests.map(request => request.path), [
    '/api/assistant/catalog/?kind=demo&q=Asterol+%26+variants&page=2',
    '/api/assistant/catalog/demo-asterol-standard/?action=compare&other=demo-asterol-value',
    '/api/assistant/catalog/demo-asterol-standard/?action=details',
  ])
  for (const request of requests) {
    assert.equal(request.headers.Authorization, 'Bearer pharmacist-token')
    assert.equal(request.signal, signal)
  }
})

test('assistant reports insufficient product data and distinguishes real and demo availability', () => {
  assert.match(resultMessage('cheaper', { results: [] }), /missing/)
  const result = { has_comparison_data: true, results: [], product: { kind: 'sourced' } }
  assert.match(resultMessage('available', result), /your pharmacy/)
  assert.match(resultMessage('available', { ...result, product: { kind: 'demo' } }), /simulated/)
  assert.match(resultMessage('cheaper', result), /pricing snapshot/)
  assert.equal(resultMessage('cheaper', { ...result, results: [{}] }), '')
})

test('assistant surfaces an API validation error', async (t) => {
  t.mock.method(globalThis, 'fetch', async () => Response.json(
    { detail: 'Choose two different products.' }, { status: 400 },
  ))
  const api = createApi('token', () => assert.fail('Unexpected session expiry'))
  await assert.rejects(api.catalogProduct('a', 'compare', 'a'), /Choose two different products/)
})

test('typed conversation sends selected catalog context only to the backend', async (t) => {
  t.mock.method(globalThis, 'fetch', async (path, options) => {
    assert.equal(path, '/api/assistant/chat/')
    assert.equal(options.method, 'POST')
    assert.equal(options.headers.Authorization, 'Bearer token')
    assert.deepEqual(JSON.parse(options.body), {
      message: 'Why is Talusin cheaper?', kind: 'sourced', selected_key: 'lb-moph-5087',
      alternative_key: 'lb-moph-6029', focused_key: 'lb-moph-6029',
    })
    return Response.json({ engine: 'gemini', answer: 'Published pack comparison.' })
  })
  const api = createApi('token', () => assert.fail('Unexpected session expiry'))
  const reply = await api.assistantChat('Why is Talusin cheaper?', 'sourced', {
    selected_key: 'lb-moph-5087', alternative_key: 'lb-moph-6029', focused_key: 'lb-moph-6029',
  })
  assert.equal(reply.engine, 'gemini')
})

test('general catalog conversation requests a results page without a medicine selection', async (t) => {
  const overview = { mode: 'with_comparisons', page: 2, has_more: false, entries: [] }
  t.mock.method(globalThis, 'fetch', async (path, options) => {
    assert.equal(path, '/api/assistant/chat/')
    assert.deepEqual(JSON.parse(options.body), {
      message: 'What medicines have substitutes?', kind: 'sourced', page: 2,
    })
    return Response.json({ engine: 'catalog', overview })
  })
  const reply = await createApi('token').assistantChat('What medicines have substitutes?', 'sourced', { page: 2 })
  assert.deepEqual(reply.overview, overview)
})
