import { useCallback, useMemo, useState } from 'react'
import Login from './pages/Login'
import Dashboard from './pages/Dashboard'
import { createApi } from './api/client'

const sessionKey = 'pharmalink.authenticated-tab'

function readTabSession() {
  try { return JSON.parse(sessionStorage.getItem(sessionKey)) } catch { return null }
}

function saveTabSession(session) {
  try {
    if (session) sessionStorage.setItem(sessionKey, JSON.stringify(session))
    else sessionStorage.removeItem(sessionKey)
  } catch { /* The live session remains usable if browser storage is disabled. */ }
}

export default function App() {
  const [session, setSession] = useState(readTabSession)
  const [sessionMessage, setSessionMessage] = useState('')
  const expire = useCallback(() => {
    saveTabSession(null)
    setSession(null)
    setSessionMessage('Your session expired. Please log in again.')
  }, [])
  const api = useMemo(() => session ? createApi(session.accessToken, expire, session.refreshToken) : null, [session, expire])

  if (!session) return <Login sessionMessage={sessionMessage} onLogin={value => {
    saveTabSession(value); setSessionMessage(''); setSession(value)
  }} />
  return <Dashboard user={session.user} api={api} onLogout={() => {
    saveTabSession(null); setSession(null); setSessionMessage('You have been logged out.')
  }} />
}
