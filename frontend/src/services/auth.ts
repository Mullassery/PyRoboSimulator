/** Login against the backend. The token lasts as long as the browser tab. */

const STORAGE_KEY = 'pyrobosim_token'

export function getToken(): string | null {
  return sessionStorage.getItem(STORAGE_KEY)
}

export function clearToken(): void {
  sessionStorage.removeItem(STORAGE_KEY)
}

/** Logs in and returns the token. Throws an Error with a message to show. */
export async function login(email: string, password: string): Promise<string> {
  const response = await fetch('/api/v1/auth/login', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ email, password }),
  })
  if (!response.ok) {
    throw new Error(
      response.status === 401
        ? 'Wrong email or password'
        : `Login failed (${response.status})`
    )
  }
  const { access_token: token } = (await response.json()) as { access_token: string }
  sessionStorage.setItem(STORAGE_KEY, token)
  return token
}
