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

/** 权限模式，与 harness/approval.py 的 PERMISSION_MODES 一一对应。 */
export type PermissionMode = 'read_only' | 'default' | 'accept_edits' | 'auto'

export type SessionDetail = {
  id: string
  title: string
  updated_at: number
  permission_mode: PermissionMode
  stats: { messages: number; tokens: number; compactions: number }
  messages: RawMessage[]
  active_run: { id: string; last_seq: number; done: boolean } | null
  pending_approvals: string[]
}

export type RunEvent =
  | { type: 'turn_start'; turn: number }
  | { type: 'interject'; text: string }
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
  | { kind: 'user'; id: string; text: string; interjected?: boolean }
  | { kind: 'assistant'; id: string; text: string }
  | ToolItem
  | { kind: 'notice'; id: string; text: string; tone: 'info' | 'error' }

/** trace JSONL 的一条记录。字段随 kind 变化，这里只声明面板用得到的。 */
export type TraceRecord = {
  kind: string
  ts: number
  event_type?: string
  turn?: number
  run_id?: string
  model?: string
  max_turns?: number
  duration_ms?: number
  finish_reason?: string
  reason?: string
  content?: string
  text?: string
  error?: string
  message_count?: number
  tool_names?: string[]
  messages?: RawMessage[]
  usage?: Record<string, number>
  tool_calls?: ToolCallPayload[]
  call?: ToolCallPayload
  result?: {
    call_id: string
    name: string
    content: string
    is_error: boolean
    duration_ms: number
  }
}

export type TraceRun = {
  run_id: string
  started_at: number | null
  model: string | null
  records: TraceRecord[]
}

export type TraceResponse = {
  path: string
  runs: TraceRun[]
}

