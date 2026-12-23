import { useEffect, useState } from 'react'
import { request, jsonPost } from './api/http'

export type Book = {
  book_id: string
  filename: string
  title: string
  format: string
  version_id: string | null
}
export type Anchor = { book_id: string; version_id: string; start: number; end: number }
export type Version = Pick<Anchor, 'book_id' | 'version_id'> & {
  length: number
  pages: number[]
  chapters: { level: number; title: string; start: number }[]
}
export type Passage = { anchor: Anchor; text: string }
export type Session = {
  session_id: string
  book_id: string
  title: string
  archived: boolean
  parent_session_id: string | null
}
export const get = request
export function requestKey() {
  // randomUUID requires a secure context. Idempotency keys only need uniqueness.
  return Array.from(crypto.getRandomValues(new Uint8Array(16)), (b) =>
    b.toString(16).padStart(2, '0'),
  ).join('')
}
export function send<T = unknown>(
  path: string,
  data: unknown = {},
  method = 'POST',
  key = requestKey(),
) {
  return request<T>(path, { ...jsonPost(data, { 'Idempotency-Key': key }), method })
}
export function useResource<T>(path: string, refresh = 0) {
  const [state, set] = useState<{ path: string; data?: T; error?: string }>({ path: '' })
  useEffect(() => {
    if (!path) {
      set({ path: '' })
      return
    }
    const ac = new AbortController()
    get<T>(path, { signal: ac.signal })
      .then((data) => {
        if (!ac.signal.aborted) set({ path, data })
      })
      .catch((e) => {
        if (!ac.signal.aborted) set({ path, error: e.message })
      })
    return () => ac.abort()
  }, [path, refresh])
  return state.path === path ? state : { path }
}
export function notify(message: string) {
  window.dispatchEvent(new CustomEvent('notice', { detail: message }))
}
export function act(action: Promise<unknown>) {
  action.catch((e) => notify(e.message))
}
export function Notices() {
  const [msg, set] = useState('')
  useEffect(() => {
    let t: number
    function show(e: Event) {
      set((e as CustomEvent).detail)
      clearTimeout(t)
      t = window.setTimeout(() => set(''), 5500)
    }
    window.addEventListener('notice', show)
    return () => {
      clearTimeout(t)
      window.removeEventListener('notice', show)
    }
  }, [])
  return msg ? (
    <button className="toast" role="alert" onClick={() => set('')}>
      {msg}
    </button>
  ) : null
}
let prefix = ''
export function scope(user: string) {
  prefix = 'read.v8.' + user + '.'
}
export function saved<T>(key: string, initial: T): T {
  try {
    return JSON.parse(localStorage.getItem(prefix + key) ?? 'null') ?? initial
  } catch {
    return initial
  }
}
export function save(key: string, value: unknown) {
  try {
    localStorage.setItem(prefix + key, JSON.stringify(value))
  } catch {
    notify('浏览器无法保存偏好')
  }
}
export function useSaved<T>(key: string, initial: T) {
  const [value, set] = useState<T>(() => saved(key, initial))
  useEffect(() => save(key, value), [key, value])
  return [value, set] as const
}
export function Theme() {
  const [theme, set] = useSaved('theme', 'system')
  useEffect(() => {
    document.documentElement.dataset.theme = theme
  }, [theme])
  return (
    <select aria-label="外观" value={theme} onChange={(e) => set(e.target.value)}>
      <option value="system">跟随系统</option>
      <option value="light">浅色</option>
      <option value="dark">深色</option>
    </select>
  )
}
