import test from 'node:test'
import assert from 'node:assert/strict'
import { canChangeSharing, sharingPayload, sharingText } from '../src/api/sharing.js'

test('only an owner with a pharmacy can change sharing', () => {
  assert.equal(canChangeSharing({ role: 'owner', pharmacy_name: 'Demo Pharmacy Beirut' }), true)
  assert.equal(canChangeSharing({ role: 'pharmacist', pharmacy_name: 'Demo Pharmacy Beirut' }), false)
  assert.equal(canChangeSharing({ role: 'owner', pharmacy_name: null }), false)
  assert.equal(canChangeSharing(null), false)
})

test('status text for on, off and loading', () => {
  assert.equal(sharingText(true).title, 'Sharing is ON')
  assert.equal(sharingText(false).title, 'Sharing is OFF')
  assert.match(sharingText(null).title, /Loading/)
})

test('only real true/false is sent to the server', () => {
  assert.deepEqual(sharingPayload(true), { shares_stock: true })
  assert.deepEqual(sharingPayload(false), { shares_stock: false })
  for (const bad of ['true', 1, null, undefined]) assert.throws(() => sharingPayload(bad), /on or off/)
})
