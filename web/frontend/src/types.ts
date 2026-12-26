/** 前后端共享的数据形状。字段名与 web/server.py 的事件编码一一对应。 */

export type ToolCallPayload = {
  call_id: string
  name: string
  arguments: Record<string, unknown>
}

export type RawMessage = {
  role: 'system' | 'user' | 'assistant' | 'tool'
  content: string
  tool_calls: ToolCallPayload[]
  tool_call_id: string | null
}

export type SessionSummary = {
  id: string
  title: string
  updated_at: number
  messages: number
  running: boolean
}

export type SessionDetail = {
  id: string
  title: string
  updated_at: number
  stats: { messages: number; tokens: number; compactions: number }
  messages: RawMessage[]
  active_run: { id: string; last_seq: number; done: boolean } | null
}

export type RunEvent =
  | { type: 'turn_start'; turn: number }
  | { type: 'text'; text: string }
  | ({ type: 'tool_call' } & ToolCallPayload)
  | {
      type: 'tool_result'
      call_id: string
      name: string
      content: string
      is_error: boolean
      duration_ms: number
    }
  | {
      type: 'approval_required'
      call_id: string
      name: string
      arguments: Record<string, unknown>
      dangerous: boolean
    }
  | { type: 'error'; message: string; recoverable: boolean }
  | { type: 'turn_end'; turn: number; reason: string; usage: Record<string, number> }
  | { type: 'run_end'; reason: 'completed' | 'cancelled' | 'error' | string }

export type ToolItem = {
  kind: 'tool'
  id: string
  callId: string
  name: string
  args: Record<string, unknown>
  status: 'running' | 'awaiting' | 'done'
  result?: string
  isError?: boolean
  durationMs?: number
  dangerous?: boolean
}

export type ChatItem =
  | { kind: 'user'; id: string; text: string }
  | { kind: 'assistant'; id: string; text: string }
  | ToolItem
  | { kind: 'notice'; id: string; text: string; tone: 'info' | 'error' }
