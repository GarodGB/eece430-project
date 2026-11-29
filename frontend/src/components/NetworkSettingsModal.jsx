import { useEffect, useRef, useState } from 'react'
import { canChangeSharing, sharingText } from '../api/sharing'

// PHAR-9 / PHAR-37: the owner turns stock sharing on or off.
// Pharmacists can open this window but can't change the setting.
export default function NetworkSettingsModal({ api, user, onClose }) {
  const dialogRef = useRef(null)
  const isOwner = canChangeSharing(user)
  const [shares, setShares] = useState(null)
  const [loading, setLoading] = useState(isOwner)
  const [saving, setSaving] = useState(false)
  const [error, setError] = useState('')
  const [notice, setNotice] = useState('')

  useEffect(() => {
    const dialog = dialogRef.current
    dialog.showModal()
    return () => dialog.close()
  }, [])

  useEffect(() => {
    if (!isOwner) return
    const controller = new AbortController()
    api.sharingStatus(controller.signal)
      .then(data => { if (!controller.signal.aborted) setShares(data.shares_stock) })
      .catch(failure => { if (!controller.signal.aborted && failure.name !== 'AbortError') setError(failure.message) })
      .finally(() => { if (!controller.signal.aborted) setLoading(false) })
    return () => controller.abort()
  }, [api, isOwner])

  async function toggle() {
    if (!isOwner || saving || loading || shares === null) return
    const next = !shares
    setSaving(true); setError(''); setNotice('')
    try {
      const data = await api.setSharing(next)
      setShares(data.shares_stock)
      setNotice(data.shares_stock ? 'Saved: your stock is now visible to nearby pharmacies.' : 'Saved: your stock is now hidden from other pharmacies.')
    } catch (failure) {
      setError(failure.message)
    } finally {
      setSaving(false)
    }
  }

  const text = sharingText(shares)
  const on = shares === true
  const switchDisabled = !isOwner || loading || saving || shares === null

  return (
    <dialog
      ref={dialogRef}
      aria-labelledby="network-settings-title"
      onCancel={(event) => {
        event.preventDefault()
        onClose()
      }}
      className="fixed inset-0 m-auto max-h-[90vh] w-[calc(100%_-_2rem)] max-w-[560px] overflow-y-auto rounded-[22px] border border-[#E2E8F0] bg-white p-6 text-[#142440] shadow-xl backdrop:bg-slate-900/40 sm:p-8"
    >
      <header className="flex items-center gap-3">
        <span
          aria-hidden="true"
          className="flex h-12 w-12 shrink-0 items-center justify-center rounded-full bg-[#E6F6F3] text-3xl font-light text-[#0B827B]"
        >
          +
        </span>
        <div>
          <h2 id="network-settings-title" className="text-xl font-bold">
            Network settings
          </h2>
          <p className="mt-1 text-xs text-[#6A7C94]">
            Control what your pharmacy shares.
          </p>
        </div>
      </header>

      <div className="mt-7 flex items-start justify-between gap-5">
        <div>
          <h3 id="sharing-label" className="text-lg font-bold">
            Share stock availability
          </h3>
          <p id="sharing-description" className="mt-2 text-sm text-[#6A7C94]">
            Let nearby pharmacies see which medicines you have.
          </p>
        </div>

        <button
          type="button"
          role="switch"
          aria-checked={on}
          disabled={switchDisabled}
          onClick={toggle}
          aria-labelledby="sharing-label"
          aria-describedby="sharing-description"
          className={`relative mt-1 h-9 w-[72px] shrink-0 rounded-full transition-colors focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-teal-700 disabled:cursor-not-allowed ${
            on ? 'bg-[#0B827B]' : 'bg-slate-300'
          } ${switchDisabled ? 'opacity-60' : ''}`}
        >
          <span
            className={`absolute left-0 top-1 h-7 w-7 rounded-full bg-white shadow-sm transition-transform ${
              on ? 'translate-x-[40px]' : 'translate-x-1'
            }`}
          />
        </button>
      </div>

      {isOwner ? (
        <div role="status" className={`mt-6 rounded-xl p-5 ${on ? 'bg-[#E6F6F3]' : 'bg-slate-100'}`}>
          <p className="font-bold text-[#0B827B]">{saving ? 'Saving…' : text.title}</p>
          {text.detail && <p className="mt-2 text-xs text-[#6A7C94]">{text.detail}</p>}
        </div>
      ) : (
        <div role="status" className="mt-6 rounded-xl bg-slate-100 p-5">
          <p className="font-bold text-[#0B827B]">Only the pharmacy owner can change this setting</p>
          <p className="mt-2 text-xs text-[#6A7C94]">Ask your pharmacy owner if you want to turn stock sharing on or off.</p>
        </div>
      )}

      {notice && <p role="status" className="mt-3 text-sm text-[#0B827B]">{notice}</p>}
      {error && <p role="alert" className="mt-3 rounded-xl bg-red-50 p-3 text-sm text-red-700">{error}</p>}

      <p className="mt-5 text-xs text-[#6A7C94]">
        Only medicine availability is shared, never quantities, patient or sales details.
      </p>

      <button
        type="button"
        onClick={onClose}
        className="mt-6 h-11 w-full rounded-lg bg-[#0B827B] text-sm font-bold text-white hover:bg-teal-800"
      >
        Done
      </button>
    </dialog>
  )
}
