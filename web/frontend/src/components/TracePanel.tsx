import { useState } from 'react'
import { ChevronDown, ChevronRight, GitBranch, Loader2, RotateCcw, X } from 'lucide-react'

import { cn } from '@/lib/utils'
import type { TraceRecord, TraceRun } from '@/types'

const DOT = {
  ok: 'bg-emerald-500',
  error: 'bg-destructive',
  model: 'bg-sky-500',
  tool: 'bg-amber-500',
  muted: 'bg-muted-foreground/40',
}

type Meta = { title: string; badge?: string; detail?: string; dot: string }

/** 去掉换行并截断，给单行摘要用。 */
function compact(text: string | undefined, limit = 90): string | undefined {
  if (!text) return undefined
  const flat = text.replace(/\s+/g, ' ').trim()
  return flat.length > limit ? `${flat.slice(0, limit)}…` : flat
}

function describe(record: TraceRecord): Meta {
  switch (record.kind) {
    case 'session':
      return {
        title: '运行开始',
        badge: record.model ?? undefined,
        detail: `max_turns=${record.max_turns ?? '-'}`,
        dot: DOT.muted,
      }
    case 'user':
      return { title: '用户输入', detail: compact(record.text), dot: DOT.muted }
    case 'model_request':
      return {
        title: '模型请求',
        badge: `${record.message_count ?? 0} 条消息`,
        detail: record.tool_names?.length ? `工具：${record.tool_names.join(', ')}` : '未携带工具',
        dot: DOT.model,
      }
    case 'model_response': {
      const tokens = record.usage?.total_tokens
      const calls = record.tool_calls?.length ?? 0
      return {
        title: '模型响应',
        badge: `${record.duration_ms ?? 0}ms`,
        detail: [
          record.finish_reason,
          tokens ? `${tokens} tokens` : null,
          calls ? `${calls} 个工具调用` : null,
        ]
          .filter(Boolean)
          .join(' · '),
        dot: calls ? DOT.tool : DOT.ok,
      }
    }
    case 'model_error':
      return { title: '模型错误', detail: compact(record.error), dot: DOT.error }
    case 'interrupted':
      return { title: '中断', detail: compact(record.error), dot: DOT.error }
    case 'event':
      switch (record.event_type) {
        case 'TurnStart':
          return { title: `第 ${record.turn} 轮开始`, dot: DOT.muted }
        case 'ToolCallEvent':
          return {
            title: `调用 ${record.call?.name ?? '工具'}`,
            detail: compact(JSON.stringify(record.call?.arguments)),
            dot: DOT.tool,
          }
        case 'ToolResultEvent':
          return {
            title: `${record.result?.name ?? '工具'} 结果`,
            badge: record.result?.duration_ms != null ? `${record.result.duration_ms}ms` : undefined,
            detail: record.result?.is_error
              ? `失败：${compact(record.result?.content)}`
              : compact(record.result?.content),
            dot: record.result?.is_error ? DOT.error : DOT.ok,
          }
        case 'TurnEnd': {
          const tokens = record.usage?.total_tokens
          return {
            title: `第 ${record.turn} 轮结束`,
            badge: record.reason,
            detail: tokens ? `${tokens} tokens` : undefined,
            dot: DOT.muted,
          }
        }
        default:
          return { title: record.event_type ?? '事件', dot: DOT.muted }
      }
    default:
      return { title: record.kind, dot: DOT.muted }
  }
}

function RecordRow({ record, base }: { record: TraceRecord; base: number }) {
  const [open, setOpen] = useState(false)
  const meta = describe(record)
  const offset = record.ts - base

  return (
    <li className="border-b border-border/50 last:border-0">
      <button
        type="button"
        onClick={() => setOpen((prev) => !prev)}
        className="flex w-full items-start gap-2 px-3 py-2 text-left hover:bg-muted/40"
      >
        <span className="mt-0.5 w-11 shrink-0 text-right font-mono text-[10px] tabular-nums text-muted-foreground">
          +{offset.toFixed(2)}s
        </span>
        <span className={cn('mt-1.5 size-1.5 shrink-0 rounded-full', meta.dot)} />
        <span className="min-w-0 flex-1">
          <span className="flex items-center gap-1.5">
            <span className="truncate text-[12px] leading-5 font-medium">{meta.title}</span>
            {meta.badge && (
              <span className="shrink-0 rounded bg-muted px-1 py-0.5 font-mono text-[10px] text-muted-foreground">
                {meta.badge}
              </span>
            )}
            {open ? (
              <ChevronDown className="ml-auto size-3 shrink-0 text-muted-foreground" />
            ) : (
              <ChevronRight className="ml-auto size-3 shrink-0 text-muted-foreground" />
            )}
          </span>
          {meta.detail && (
            <span className="mt-0.5 block truncate font-mono text-[10.5px] text-muted-foreground">
              {meta.detail}
            </span>
          )}
        </span>
      </button>
      {open && (
        <pre className="mx-3 mb-2 max-h-72 overflow-auto rounded bg-muted/50 p-2 font-mono text-[10.5px] leading-relaxed whitespace-pre-wrap">
          {JSON.stringify(record, null, 2)}
        </pre>
      )}
    </li>
  )
}

type Props = {
  runs: TraceRun[]
  active: TraceRun | null
  loading: boolean
  onSelectRun: (runId: string) => void
  onReplay: (runId: string) => void
  onFork: (runId: string, text?: string) => void
  onClose: () => void
}

export function TracePanel({ runs, active, loading, onSelectRun, onReplay, onFork, onClose }: Props) {
  const base = active?.started_at ?? active?.records[0]?.ts ?? 0

  const fork = () => {
    if (!active) return
    const origin = active.records.find((record) => record.kind === 'user')?.text ?? ''
    // 不弹原生 prompt（会被浏览器拦截，静默失败），把原文交给输入框编辑
    onFork(active.run_id, origin)
  }

  return (
    <aside className="flex w-[320px] shrink-0 flex-col border-l xl:w-[380px]">
      <div className="flex h-14 shrink-0 items-center gap-2 border-b px-3">
        <span className="text-xs font-medium">运行轨迹</span>
        {loading && <Loader2 className="size-3 animate-spin text-muted-foreground" />}
        <div className="ml-auto flex items-center gap-1">
          {runs.length > 1 && (
            <select
              value={active?.run_id ?? ''}
              onChange={(event) => onSelectRun(event.target.value)}
              className="max-w-24 rounded border bg-background px-1 py-1 text-[11px] text-muted-foreground"
            >
              {runs.map((run, index) => (
                <option key={run.run_id} value={run.run_id}>
                  第 {index + 1} 轮
                </option>
              ))}
            </select>
          )}
          {active && (
            <button
              type="button"
              onClick={fork}
              className="flex items-center gap-1 rounded border px-1.5 py-1 text-[11px] text-muted-foreground hover:bg-muted"
              title="从这一轮之前分叉：历史截到这一轮开始，输入可以改，用真实模型重跑"
            >
              <GitBranch className="size-3" />
              分叉
            </button>
          )}
          {active && (
            <button
              type="button"
              onClick={() => active && onReplay(active.run_id)}
              className="flex items-center gap-1 rounded border px-1.5 py-1 text-[11px] text-muted-foreground hover:bg-muted"
              title="在新会话里重放这一轮：模型响应来自 trace，工具真实执行"
            >
              <RotateCcw className="size-3" />
              重放
            </button>
          )}
          <button
            type="button"
            onClick={onClose}
            className="rounded p-1 text-muted-foreground hover:bg-muted"
            title="收起轨迹"
          >
            <X className="size-3.5" />
          </button>
        </div>
      </div>

      <div className="flex-1 overflow-y-auto">
        {!active ? (
          <div className="px-4 py-8 text-center text-xs leading-relaxed text-muted-foreground">
            还没有轨迹。
            <br />
            发一条消息后，这里会出现每次模型调用与工具执行的原始记录。
          </div>
        ) : (
          <ol className="flex flex-col">
            {active.records.map((record, index) => (
              <RecordRow key={`${record.kind}-${record.ts}-${index}`} record={record} base={base} />
            ))}
          </ol>
        )}
      </div>

      <div className="shrink-0 border-t px-3 py-2 text-[10px] leading-relaxed text-muted-foreground">
        {active ? `${active.records.length} 条记录` : '暂无记录'} · 直接读 trace JSONL
        <br />
        逐 token 文本不落盘，完整文本在「模型响应」里
      </div>
    </aside>
  )
}
