import { useEffect, useRef, useState } from 'react'
import { ApiError } from '../../../shared/api/http'
import { cancelRun, getRun, getRunEvents, submitRun, subscribeRun } from '../runsApi'
import { advanceCursor, isTerminal } from '../runEvents'
import { clearPending, getPending, newQuestion, savePending } from '../pendingQuestion'
import type { PendingQuestion, ReadingAnchor, Run, RunEvent, RunStatus, Turn } from '../types'

const pause = (ms: number, signal: AbortSignal) => new Promise<void>(resolve => {
  if (signal.aborted) return resolve()
  const timer = setTimeout(done, ms)
  signal.addEventListener('abort', done, { once: true })
  function done() {
    clearTimeout(timer)
    signal.removeEventListener('abort', done)
    resolve()
  }
})

export function useQuestionRun(session: string | null) {
  const [request, setRequest] = useState(() => session ? getPending(session) : null)
  const [question, setQuestion] = useState(request?.question || '')
  const [result, setResult] = useState<Turn | null>(null)
  const [status, setStatus] = useState<RunStatus | null>(request ? 'queued' : null)
  const [problem, setProblem] = useState<unknown>()
  const [reconnecting, setReconnecting] = useState(false)
  const [cancelling, setCancelling] = useState(false)
  const [run, setRun] = useState<Run | null>(null)
  const [settled, setSettled] = useState(0)
  const [busy, setBusy] = useState(Boolean(request))
  const inFlight = useRef(Boolean(request))
  const pending = useRef(request)
  const cancelController = useRef<AbortController | null>(null)

  useEffect(() => () => cancelController.current?.abort(), [])

  useEffect(() => {
    if (!request) return
    const controller = new AbortController()
    const { signal } = controller

    async function execute(initial: PendingQuestion) {
      let current = initial
      let snapshot = current.run_id ? await getRun(current.run_id, signal) : await submitRun(current, signal)
      if (signal.aborted) return
      const runId = snapshot.run_id
      current = { ...current, run_id: runId }
      pending.current = current
      savePending(current)
      let cursor = 0
      let failures = 0

      function consume(event: RunEvent) {
        const next = advanceCursor(cursor, runId, event)
        if (signal.aborted || next === cursor) return !signal.aborted
        cursor = next
        if (event.type === 'running' || event.type === 'started') setStatus('running')
        return !isTerminal(event.type)
      }

      while (!signal.aborted) {
        setRun(snapshot)
        setStatus(snapshot.status)
        if (snapshot.cancel_requested_at) setCancelling(true)
        if (isTerminal(snapshot.status)) {
          if (snapshot.status === 'completed' && snapshot.result) {
            clearPending(current.session_id)
            setResult(snapshot.result)
          }
          setSettled(value => value + 1)
          setReconnecting(false)
          return
        }
        try {
          await subscribeRun(runId, cursor, signal, consume)
          if (signal.aborted) return
          snapshot = await getRun(runId, signal)
          failures = 0
          setReconnecting(false)
        } catch (error) {
          if (signal.aborted) return
          if (error instanceof ApiError && [401, 403, 404].includes(error.status)) throw error
          setReconnecting(true)
          await pause(800 * Math.min(failures + 1, 5), signal)
          if (signal.aborted) return
          try {
            const page = await getRunEvents(runId, cursor, signal)
            page.events.forEach(consume)
            snapshot = await getRun(runId, signal)
            failures = 0
          } catch (fallbackError) {
            if (signal.aborted) return
            failures += 1
            if (failures >= 4 || (fallbackError instanceof ApiError && [401, 403, 404].includes(fallbackError.status))) {
              throw fallbackError
            }
          }
        }
        if (!signal.aborted && !isTerminal(snapshot.status)) await pause(250, signal)
      }
    }

    // A mount that is immediately replaced has no request to resume or submit.
    void Promise.resolve().then(() => {
      if (!signal.aborted) return execute(request)
    }).catch(error => {
      if (!signal.aborted) setProblem(error)
    }).finally(() => {
      if (signal.aborted) return
      inFlight.current = false
      setBusy(false)
      setCancelling(false)
      setReconnecting(false)
    })
    return () => controller.abort()
  }, [request])

  function start(value: PendingQuestion) {
    if (inFlight.current) return
    inFlight.current = true
    pending.current = value
    savePending(value)
    setQuestion(value.question)
    setStatus('queued')
    setProblem(undefined)
    setRun(null)
    setBusy(true)
    setRequest({ ...value })
  }

  return {
    question, busy, result, status, problem, reconnecting, cancelling, run, settled,
    send: (value: string, anchor?: ReadingAnchor) => {
      if (session) start(newQuestion(session, value, anchor))
    },
    retry: () => {
      const previous = pending.current
      if (!previous) return
      if (status && isTerminal(status) && status !== 'completed') {
        start({ ...previous, run_id: undefined, key: crypto.randomUUID() })
      } else {
        start(previous)
      }
    },
    cancel: async () => {
      if (!run || !busy || cancelController.current) return
      const controller = new AbortController()
      cancelController.current = controller
      setCancelling(true)
      try {
        const snapshot = await cancelRun(run.run_id, controller.signal)
        if (!controller.signal.aborted) {
          setRun(current => current?.run_id === run.run_id ? snapshot : current)
          setCancelling(Boolean(snapshot.cancel_requested_at))
        }
      } catch (error) {
        if (!controller.signal.aborted) {
          setProblem(error)
          setCancelling(false)
        }
      } finally {
        cancelController.current = null
      }
    },
  }
}
