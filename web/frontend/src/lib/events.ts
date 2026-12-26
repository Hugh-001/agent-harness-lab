import type { ChatItem, RawMessage, RunEvent } from '@/types'

export const uid = () => crypto.randomUUID()

const notice = (text: string, tone: 'info' | 'error' = 'info'): ChatItem => ({
  kind: 'notice',
  id: uid(),
  text,
  tone,
})

/** 把 run 事件折叠成对话条目。纯函数，方便排查渲染顺序问题。 */
export function applyEvent(items: ChatItem[], event: RunEvent): ChatItem[] {
  switch (event.type) {
    case 'text': {
      const last = items[items.length - 1]
      // 连续的文本增量追加到同一个气泡；工具之后的新文本另起一条
      if (last && last.kind === 'assistant') {
        return [...items.slice(0, -1), { ...last, text: last.text + event.text }]
      }
      return [...items, { kind: 'assistant', id: uid(), text: event.text }]
    }
    case 'interject':
      // 运行中补充的指令：不本地插入，等事件回来，刷新重连后也能还原
      return [...items, { kind: 'user', id: uid(), text: event.text, interjected: true }]
    case 'tool_call':
      return [
        ...items,
        {
          kind: 'tool',
          id: uid(),
          callId: event.call_id,
          name: event.name,
          args: event.arguments,
          status: 'running',
        },
      ]
    case 'approval_required':
      return items.map((item) =>
        item.kind === 'tool' && item.callId === event.call_id
          ? { ...item, status: 'awaiting', dangerous: event.dangerous, args: event.arguments }
          : item,
      )
    case 'tool_result':
      return items.map((item) =>
        item.kind === 'tool' && item.callId === event.call_id
          ? {
              ...item,
              status: 'done',
              result: event.content,
              isError: event.is_error,
              durationMs: event.duration_ms,
            }
          : item,
      )
    case 'error':
      return [...items, notice(event.message, 'error')]
    case 'turn_end':
      if (event.reason === 'truncated') return [...items, notice('输出被 max_tokens 截断，本轮回答不完整', 'error')]
      if (event.reason === 'max_turns') return [...items, notice('达到最大轮数，已停止', 'error')]
      return items
    case 'run_end':
      return event.reason === 'cancelled' ? [...items, notice('本轮已取消', 'info')] : items
    default:
      return items
  }
}

/** 用会话历史重建界面：工具结果按 tool_call_id 挂回对应的工具卡片。 */
export function itemsFromMessages(messages: RawMessage[]): ChatItem[] {
  const items: ChatItem[] = []
  for (const message of messages) {
    if (message.role === 'user') {
      items.push({ kind: 'user', id: uid(), text: message.content })
      continue
    }
    if (message.role === 'assistant') {
      if (message.content) items.push({ kind: 'assistant', id: uid(), text: message.content })
      for (const call of message.tool_calls) {
        items.push({
          kind: 'tool',
          id: uid(),
          callId: call.call_id,
          name: call.name,
          args: call.arguments,
          status: 'done',
        })
      }
      continue
    }
    if (message.role === 'tool') {
      const index = items.findLastIndex(
        (item) => item.kind === 'tool' && item.callId === message.tool_call_id,
      )
      const target = index >= 0 ? items[index] : undefined
      if (target && target.kind === 'tool') {
        items[index] = { ...target, result: message.content }
      }
    }
  }
  return items
}
