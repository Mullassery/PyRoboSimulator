import { fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { getToken } from '../../services/auth'
import Login from '../Login'

function submit(status: number, body: unknown) {
  const fetchMock = vi.fn().mockResolvedValue({
    ok: status === 200,
    status,
    json: async () => body,
  })
  vi.stubGlobal('fetch', fetchMock)
  const onLogin = vi.fn()
  render(<Login onLogin={onLogin} />)
  fireEvent.change(screen.getByLabelText('Email'), { target: { value: 'a@example.com' } })
  fireEvent.change(screen.getByLabelText('Password'), { target: { value: 'pw' } })
  fireEvent.click(screen.getByRole('button'))
  return { onLogin, fetchMock }
}

describe('Login', () => {
  afterEach(() => {
    vi.unstubAllGlobals()
    sessionStorage.clear()
    document.body.innerHTML = ''
  })

  it('stores the token and passes it on', async () => {
    const { onLogin, fetchMock } = submit(200, { access_token: 'tok' })
    await waitFor(() => expect(onLogin).toHaveBeenCalledWith('tok'))
    expect(getToken()).toBe('tok')
    expect(JSON.parse(fetchMock.mock.calls[0][1].body)).toEqual({
      email: 'a@example.com',
      password: 'pw',
    })
  })

  it('shows why it failed', async () => {
    const { onLogin } = submit(401, {})
    await waitFor(() =>
      expect(screen.getByRole('alert').textContent).toBe('Wrong email or password')
    )
    expect(onLogin).not.toHaveBeenCalled()
    expect(getToken()).toBeNull()
  })
})
