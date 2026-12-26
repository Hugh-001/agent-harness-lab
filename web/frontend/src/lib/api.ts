import type { PermissionMode, RunEvent, SessionDetail, SessionSummary, TraceResponse } from '@/types'

async function readError(response: Response): Promise<string> {
  try {
    const payload = await response.json()
    if (typeof payload?.detail === 'string') return payload.detail
    return JSON.stringify(payload)
  } catch {
    return `${response.status} ${response.statusText}`
  }
}

async function getJSON<T>(url: string): Promise<T> {
  const response = await fetch(url)
  if (!response.ok) throw new Error(await readError(response))
  return response.json() as Promise<T>
}

async function sendJSON<T>(url: string, method: string, body?: unknown): Promise<T> {
  const response = await fetch(url, {
    method,
    headers: body === undefined ? undefined : { 'Content-Type': 'application/json' },
    body: body === undefined ? undefined : JSON.stringify(body),
  })
  if (!response.ok) throw new Error(await readError(response))
  return response.json() as Promise<T>
}

const postJSON = <T,>(url: string, body?: unknown) => sendJSON<T>(url, 'POST', body)

export const api = {
  listSessions: (q?: string) =>
    getJSON<SessionSummary[]>(`/api/sessions${q ? `?q=${encodeURIComponent(q)}` : ''}`),
  createSession: () => postJSON<{ id: string }>('/api/sessions'),
  getSession: (id: string) => getJSON<SessionDetail>(`/api/sessions/${id}`),
  renameSession: (id: string, title: string) =>
    sendJSON<{ id: string; title: string }>(`/api/sessions/${id}`, 'PATCH', { title }),
  removeSession: (id: string) => sendJSON<{ deleted: boolean }>(`/api/sessions/${id}`, 'DELETE'),
  exportUrl: (id: string) => `/api/sessions/${id}/export`,
  initAgentsMd: (overwrite = false) =>
    postJSON<{ path: string; bytes: number }>('/api/workspace/agents-md', { overwrite }),
  sendMessage: (id: string, text: string, permissionMode?: PermissionMode) =>
    postJSON<{ run_id: string; permission_mode: PermissionMode }>(
      `/api/sessions/${id}/messages`,
      { text, permission_mode: permissionMode },
    ),
  approve: (runId: string, callId: string, approved: boolean, remember = false) =>
    postJSON<{ ok: boolean }>(`/api/runs/${runId}/approval`, {
      call_id: callId,
      approved,
      remember,
    }),
  cancel: (runId: string) => postJSON<{ cancelled: boolean }>(`/api/runs/${runId}/cancel`),
  interject: (runId: string, text: string) =>
    postJSON<{ accepted: boolean; queued: number }>(`/api/runs/${runId}/interject`, { text }),
  replay: (sessionId: string, runId: string) =>
    postJSON<{ session_id: string; run_id: string }>(`/api/sessions/${sessionId}/replay`, {
      run_id: runId,
    }),
  fork: (sessionId: string, runId: string, text?: string) =>
    postJSON<{ session_id: string; run_id: string }>(`/api/sessions/${sessionId}/fork`, {
      run_id: runId,
      text,
    }),
  getTrace: (id: string) => getJSON<TraceResponse>(`/api/sessions/${id}/trace`),
}

/**
 * 订阅 run 事件。EventSource 只支持 GET，所以先用 POST 提交消息，
 * 再用它拉取 /events；断线后浏览器会自动带 Last-Event-ID 重连，
 * 服务端凭 seq 补齐，不丢事件。
 */
export function subscribe(
  sessionId: string,
  after: number,
  onEvent: (event: RunEvent) => void,
): () => void {
  const source = new EventSource(`/api/sessions/${sessionId}/events?after=${after}`)
  source.onmessage = (message) => {
    const event = JSON.parse(message.data) as RunEvent
    onEvent(event)
    // run 结束后主动关闭，避免 EventSource 自动重连造成空转
    if (event.type === 'run_end') source.close()
  }
  return () => source.close()
}
