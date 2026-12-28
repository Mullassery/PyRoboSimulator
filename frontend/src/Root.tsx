import { useState } from 'react'
import App from './App'
import Login from './components/Login'
import { clearToken, getToken } from './services/auth'

/** The viewer, behind a login: the backend only streams to a simulation's owner. */
export default function Root() {
  const [token, setToken] = useState(getToken)

  if (!token) return <Login onLogin={setToken} />

  const handleLogout = () => {
    clearToken()
    setToken(null)
  }
  return <App token={token} onLogout={handleLogout} />
}
