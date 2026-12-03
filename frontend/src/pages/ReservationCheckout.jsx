import { useEffect, useRef, useState } from 'react'
import { discountPercent, discountedTotal, money, priceCents, salePayload } from '../api/cart'
import { damanSplit } from '../api/daman'

export default function ReservationCheckout({ reservation, working, serverError, onConfirm, onClose }) {
  const dialog = useRef(null)
  const [payment, setPayment] = useState('cash')
  const [discount, setDiscount] = useState('')
  const [damanNumber, setDamanNumber] = useState('')
  const [rx, setRx] = useState(false)
  const [error, setError] = useState('')
  const subtotal = priceCents(reservation.unit_price) * reservation.quantity
  let total = null
  try { total = discountedTotal(subtotal, discountPercent(discount)) } catch { /* Invalid estimate. */ }
  const insurance = payment === 'insurance'
  const split = insurance && total !== null ? damanSplit(total) : null
  useEffect(() => { dialog.current.showModal() }, [])

  function submit(event) {
    event.preventDefault()
    if (working) return
    try {
      const { items, ...payload } = salePayload([{
        name: reservation.medicine_name, barcode: reservation.medicine_barcode,
        quantity: reservation.quantity, needs_prescription: reservation.needs_prescription,
      }], payment, discount, rx, { damanNumber })
      if (items.length) onConfirm(payload)
    } catch (failure) { setError(failure.message) }
  }

  return <dialog ref={dialog} aria-labelledby="reservation-buy-title"
    onCancel={event => { event.preventDefault(); if (!working) onClose() }}
    className="m-auto w-[calc(100%-2rem)] max-w-md rounded-2xl p-6 text-slate-800 shadow-xl backdrop:bg-slate-900/60">
    <form onSubmit={submit} className="space-y-4">
      <h2 id="reservation-buy-title" className="text-xl font-bold">Complete reserved sale</h2>
      <p>{reservation.medicine_name} · {reservation.quantity} held units</p>
      <p>Customer {reservation.customer_name}</p>
      <p>Unit price ${reservation.unit_price} · Subtotal ${money(subtotal)}</p>
      <label className="block">Payment method
        <select value={payment} onChange={event => setPayment(event.target.value)} className="ml-2 rounded border p-2">
          <option value="cash">Cash</option><option value="card">Card</option><option value="insurance">Daman</option>
        </select>
      </label>
      {insurance && <label className="block">Daman number
        <input required inputMode="numeric" pattern="[0-9]{1,20}" maxLength={20} value={damanNumber}
          onChange={event => setDamanNumber(event.target.value)} className="ml-2 rounded border p-2" />
      </label>}
      <label className="block">Discount %
        <input type="number" min="0" max="100" step="0.01" value={discount}
          onChange={event => setDiscount(event.target.value)} className="ml-2 w-24 rounded border p-2" />
      </label>
      {reservation.needs_prescription && <label className="block">
        <input type="checkbox" required checked={rx} onChange={event => setRx(event.target.checked)} /> Prescription checked
      </label>}
      <p className="font-semibold">Estimated total {total === null ? '—' : `$${money(total)}`}</p>
      {split && <p>Customer pays ${money(split.customer)} · Daman pays ${money(split.daman)}</p>}
      {(serverError || error) && <p role="alert" className="text-sm text-red-700">{serverError || error}</p>}
      <div className="flex justify-end gap-3">
        <button type="button" disabled={working} onClick={onClose}>Cancel</button>
        <button type="submit" disabled={working || total === null} className="rounded-xl bg-teal-700 px-4 py-2 font-semibold text-white">Confirm purchase</button>
      </div>
    </form>
  </dialog>
}
