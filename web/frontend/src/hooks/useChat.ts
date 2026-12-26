import { useCallback, useEffect, useRef, useState } from 'react'

import { api, subscribe } from '@/lib/api'
import { applyEvent, itemsFromMessages, uid } from '@/lib/events'
import type { ChatItem, SessionSummary } from '@/types'

/**
 * 会话状态机：一次只挂一个会话、一个 run。
 * run 结束后服务端仍保留事件缓冲，所以页面刷新也能接上正在跑的任务。
 */
export function useChat() {
  const [sessions, setSessions] = useState<SessionSummary[]>([])
  const [sessionId, setSessionId] = useState<string | null>(null)
  const [title, setTitle] = useState('新会话')
  const [items, setItems] = useState<ChatItem[]>([])
  const [running, setRunning] = useState(false)
  const [runId, setRunId] = useState<string | null>(null)
  const [error, setError] = useState<string | null>(null)

  const sessionRef = useRef<string | null>(null)
  const closer = useRef<(() => void) | null>(null)

  const refresh = useCallback(async () => {
    try {
      setSessions(await api.listSessions())
    } catch (exc) {
      setError(String(exc))
    }
  }, [])

  const detach = useCallback(() => {
    closer.current?.()
    closer.current = null
  }, [])

  const attach = useCallback(
    (sid: string, after: number) => {
      detach()
      closer.current = subscribe(sid, after, (event) => {
        setItems((prev) => applyEvent(prev, event))
        if (event.type === 'run_end') {
          setRunning(false)
          setRunId(null)
          void refresh()
        }
      })
    },
    [detach, refresh],
  )

  const open = useCallback(
    async (id: string) => {
      detach()
      setError(null)
      try {
        const detail = await api.getSession(id)
        sessionRef.current = id
        setSessionId(id)
        setTitle(detail.title || '新会话')
        const history = itemsFromMessages(detail.messages)
        const active = detail.active_run
        if (active && !active.done) {
          // 只补发未读事件：已经在跑的输出早于 last_seq，历史里还看不到
          history.push({
            kind: 'notice',
            id: uid(),
            text: '已接续正在进行的运行，进行中的输出可能不完整',
            tone: 'info',
          })
          setRunning(true)
          setRunId(active.id)
          attach(id, active.last_seq)
        } else {
          setRunning(false)
          setRunId(null)
        }
        setItems(history)
      } catch (exc) {
        setError(String(exc))
      }
    },
    [attach, detach],
  )

  const create = useCallback(async () => {
    detach()
    setError(null)
    try {
      const created = await api.createSession()
      sessionRef.current = created.id
      setSessionId(created.id)
      setTitle('新会话')
      setItems([])
      setRunning(false)
      setRunId(null)
      await refresh()
    } catch (exc) {
      setError(String(exc))
    }
  }, [detach, refresh])

  const send = useCallback(
    async (text: string) => {
      const content = text.trim()
      if (!content || running) return
      try {
        let sid = sessionRef.current
        if (!sid) {
          const created = await api.createSession()
          sid = created.id
          sessionRef.current = sid
          setSessionId(sid)
          setTitle(content.slice(0, 40))
        }
        const { run_id } = await api.sendMessage(sid, content)
        setError(null)
        setItems((prev) => [...prev, { kind: 'user', id: uid(), text: content }])
        setRunning(true)
        setRunId(run_id)
        attach(sid, 0)
        void refresh()
      } catch (exc) {
        setError(String(exc))
      }
    },
    [attach, refresh, running],
  )

  const approve = useCallback(
    async (callId: string, approved: boolean, remember: boolean) => {
      if (!runId) return
      try {
        await api.approve(runId, callId, approved, remember)
        // 只把"等待确认"降级为"执行中"：POST 返回可能晚于 tool_result 事件，
        // 无条件改状态会把已经完成的卡片打回执行中
        setItems((prev) =>
          prev.map((item) =>
            item.kind === 'tool' && item.callId === callId && item.status === 'awaiting'
              ? { ...item, status: 'running' }
              : item,
          ),
        )
      } catch (exc) {
        setError(String(exc))
      }
    },
    [runId],
  )

  const cancel = useCallback(async () => {
    if (!runId) return
    try {
      await api.cancel(runId)
    } catch (exc) {
      setError(String(exc))
    }
  }, [runId])

  useEffect(() => {
    void (async () => {
      try {
        const list = await api.listSessions()
        setSessions(list)
        if (list.length > 0) await open(list[0].id)
      } catch (exc) {
        setError(String(exc))
      }
    })()
    return () => detach()
  }, [detach, open])

  return {
    sessions,
    sessionId,
    title,
    items,
    running,
    error,
    dismissError: () => setError(null),
    refresh,
    open,
    create,
    send,
    approve,
    cancel,
  }
}
