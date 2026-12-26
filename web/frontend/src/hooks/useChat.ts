import { useCallback, useEffect, useRef, useState } from 'react'

import { api, subscribe } from '@/lib/api'
import { applyEvent, itemsFromMessages, uid } from '@/lib/events'
import type { ChatItem, PermissionMode, SessionSummary } from '@/types'

const MODE_KEY = 'agent-harness:mode'
const MODES: PermissionMode[] = ['read_only', 'default', 'accept_edits', 'auto']

const readMode = (): PermissionMode => {
  const stored = localStorage.getItem(MODE_KEY)
  return MODES.includes(stored as PermissionMode) ? (stored as PermissionMode) : 'default'
}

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
  // 权限模式：本机偏好存 localStorage，打开会话时以会话记录的为准
  const [mode, setModeState] = useState<PermissionMode>(readMode)
  // 本轮运行的轮数与 token 汇总，来自 turn_start / turn_end 事件
  const [stats, setStats] = useState({ turns: 0, tokens: 0 })

  const sessionRef = useRef<string | null>(null)
  const closer = useRef<(() => void) | null>(null)

  const setMode = useCallback((next: PermissionMode) => {
    setModeState(next)
    localStorage.setItem(MODE_KEY, next)
  }, [])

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
        if (event.type === 'turn_start') {
          setStats((prev) => ({ ...prev, turns: event.turn }))
        } else if (event.type === 'turn_end') {
          const tokens = event.usage?.total_tokens ?? 0
          setStats((prev) => ({ ...prev, tokens: prev.tokens + tokens }))
        }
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
        setMode(detail.permission_mode ?? 'default')
        setStats({ turns: 0, tokens: 0 })
        const history = itemsFromMessages(detail.messages)
        const active = detail.active_run
        if (active && !active.done) {
          // 订阅只能拿到 last_seq 之后的事件；已经发出的 approval_required 会错过，
          // 所以用服务端的 pending_approvals 把卡片状态补回来
          const pending = new Set(detail.pending_approvals ?? [])
          for (const [index, item] of history.entries()) {
            if (item.kind === 'tool' && pending.has(item.callId)) {
              history[index] = { ...item, status: 'awaiting' }
            }
          }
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
    [attach, detach, setMode],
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
      setStats({ turns: 0, tokens: 0 })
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
        const { run_id, permission_mode } = await api.sendMessage(sid, content, mode)
        setError(null)
        setMode(permission_mode)
        setStats({ turns: 0, tokens: 0 })
        setItems((prev) => [...prev, { kind: 'user', id: uid(), text: content }])
        setRunning(true)
        setRunId(run_id)
        attach(sid, 0)
        void refresh()
      } catch (exc) {
        setError(String(exc))
      }
    },
    [attach, refresh, running, mode, setMode],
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

  /** 运行中补充指令：排队到下一轮开始前，不打断当前执行。 */
  const interject = useCallback(
    async (text: string) => {
      const content = text.trim()
      if (!content || !runId) return
      try {
        await api.interject(runId, content)
        setError(null)
      } catch (exc) {
        setError(String(exc))
      }
    },
    [runId],
  )

  /** 在新会话里重放某一轮：模型响应来自 trace，工具真实执行。 */
  const replayRun = useCallback(
    async (targetRunId: string) => {
      const sid = sessionRef.current
      if (!sid) return
      try {
        const result = await api.replay(sid, targetRunId)
        setError(null)
        await open(result.session_id)
        void refresh()
      } catch (exc) {
        setError(String(exc))
      }
    },
    [open, refresh],
  )

  /** 从某一轮之前分叉：历史截到该轮起点，输入可改写，用真实模型重跑。 */
  const forkRun = useCallback(
    async (targetRunId: string, text?: string) => {
      const sid = sessionRef.current
      if (!sid) return
      try {
        const result = await api.fork(sid, targetRunId, text)
        setError(null)
        await open(result.session_id)
        void refresh()
      } catch (exc) {
        setError(String(exc))
      }
    },
    [open, refresh],
  )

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
    mode,
    setMode,
    stats,
    dismissError: () => setError(null),
    refresh,
    open,
    create,
    send,
    interject,
    replayRun,
    forkRun,
    approve,
    cancel,
  }
}
