import { useCallback, useEffect, useMemo, useRef, useState } from 'react'

import { api } from '@/lib/api'
import type { TraceResponse, TraceRun } from '@/types'

/**
 * 轨迹面板的数据源。
 *
 * trace 每行都 flush，所以 run 正在跑时也能读到已经发生的模型调用；
 * 面板打开期间每 2 秒补一次，跑完再补最后一次，避免漏掉收尾记录。
 */
export function useTrace(sessionId: string | null, open: boolean, running: boolean) {
  const [data, setData] = useState<TraceResponse | null>(null)
  const [runId, setRunId] = useState<string | null>(null)
  const [loading, setLoading] = useState(false)
  const [error, setError] = useState<string | null>(null)

  const load = useCallback(async (id: string) => {
    try {
      setLoading(true)
      setData(await api.getTrace(id))
      setError(null)
    } catch (exc) {
      setError(String(exc))
    } finally {
      setLoading(false)
    }
  }, [])

  // 切会话先清空，否则会短暂显示上一个会话的轨迹
  useEffect(() => {
    setData(null)
    setRunId(null)
    setError(null)
  }, [sessionId])

  useEffect(() => {
    if (!open || !sessionId) return
    void load(sessionId)
  }, [open, sessionId, load])

  useEffect(() => {
    if (!open || !running || !sessionId) return
    const timer = setInterval(() => void load(sessionId), 2000)
    return () => clearInterval(timer)
  }, [open, running, sessionId, load])

  const wasRunning = useRef(running)
  useEffect(() => {
    if (wasRunning.current && !running && open && sessionId) void load(sessionId)
    wasRunning.current = running
  }, [running, open, sessionId, load])

  const runs = useMemo(() => data?.runs ?? [], [data])
  // 默认看最新一轮
  const active: TraceRun | null = useMemo(() => {
    if (runs.length === 0) return null
    return runs.find((item) => item.run_id === runId) ?? runs[runs.length - 1]
  }, [runs, runId])

  const reload = useCallback(() => {
    if (sessionId) void load(sessionId)
  }, [sessionId, load])

  return { runs, active, select: setRunId, loading, error, reload }
}
