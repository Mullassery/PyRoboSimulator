import { act, renderHook } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { useWebSocket } from '../useWebSocket'

class FakeSocket {
  static OPEN = 1
  static all: FakeSocket[] = []
  readyState = 0
  binaryType = ''
  sent: string[] = []
  onopen?: () => void
  onclose?: () => void
  onmessage?: (event: { data: ArrayBuffer }) => void
  constructor(
    public url: string,
    public protocols: string[]
  ) {
    FakeSocket.all.push(this)
  }
  send(text: string) {
    this.sent.push(text)
  }
  close() {
    this.readyState = 3
    this.onclose?.()
  }
}

describe('useWebSocket', () => {
  beforeEach(() => {
    FakeSocket.all = []
    vi.stubGlobal('WebSocket', FakeSocket)
  })
  afterEach(() => vi.unstubAllGlobals())

  it('sends the token as a subprotocol, not in the URL', () => {
    renderHook(() => useWebSocket('7', 'secret.token'))
    expect(FakeSocket.all[0].protocols).toEqual(['bearer', 'secret.token'])
    expect(FakeSocket.all[0].url).toMatch(/\/ws\/simulations\/7\/stream$/)
  })

  it('tells a refused connection from one that ended', () => {
    const { result } = renderHook(() => useWebSocket('7', 't'))
    act(() => FakeSocket.all[0].close())
    expect(result.current.isRefused).toBe(true)

    const second = renderHook(() => useWebSocket('8', 't'))
    act(() => {
      FakeSocket.all[1].readyState = 1
      FakeSocket.all[1].onopen?.()
    })
    expect(second.result.current.isConnected).toBe(true)
    act(() => second.result.current.sendCommand({ type: 'pause', payload: {} }))
    expect(FakeSocket.all[1].sent).toEqual(['{"type":"pause","payload":{}}'])
    act(() => FakeSocket.all[1].close())
    expect(second.result.current.isRefused).toBe(false)
  })

  it('closes a socket that is still connecting when it is left', () => {
    const { unmount } = renderHook(() => useWebSocket('7', 't'))
    unmount()
    expect(FakeSocket.all[0].readyState).toBe(3)
  })
})
