import test from 'node:test'
import assert from 'node:assert/strict'
import { engineLabel } from '../src/api/assistant.js'

test('Gemini answers say Gemini helped and PharmaLink checked the facts', () => {
  assert.equal(engineLabel('gemini', 'grounded_tools'), 'Answered with Gemini · facts checked by PharmaLink')
})

test('local answers explain in plain words why Gemini was not used', () => {
  assert.equal(engineLabel('catalog', 'missing_key'), 'Answered by PharmaLink · Gemini is off (no API key)')
  assert.equal(engineLabel('catalog', 'tool_plan_invalid'), "Answered by PharmaLink · Gemini's plan was rejected")
  assert.equal(engineLabel('catalog', 'provider_error'), 'Answered by PharmaLink · Gemini is unavailable')
})

test('unknown or missing reasons never show internal codes', () => {
  assert.equal(engineLabel('catalog', 'some_new_code'), 'Answered by PharmaLink')
  assert.equal(engineLabel('catalog', undefined), 'Answered by PharmaLink')
})
