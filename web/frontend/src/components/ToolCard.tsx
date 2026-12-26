import { useEffect, useState } from 'react'
import {
  AlertTriangle,
  Check,
  ChevronDown,
  ChevronRight,
  Loader2,
  ShieldQuestion,
  Wrench,
} from 'lucide-react'

import { Button } from '@/components/ui/button'
import { cn } from '@/lib/utils'
import type { ToolItem } from '@/types'

const WRITE_TOOLS = new Set(['write_file', 'edit_file'])

function argsSummary(item: ToolItem): string {
  const args = item.args as Record<string, unknown>
  if (typeof args.command === 'string') return args.command
  if (typeof args.path === 'string') return args.path
  const text = JSON.stringify(args)
  return text.length > 80 ? `${text.slice(0, 80)}…` : text
}

/** 工具结果里带 unified diff 时拆成"说明 + 差异"，前端按行着色。 */
function splitDiff(text: string): { head: string; diff: string } | null {
  const lines = text.split('\n')
  const index = lines.findIndex((line) => line.startsWith('@@'))
  if (index < 0) return null
  let start = index
  while (start > 0 && (lines[start - 1].startsWith('--- ') || lines[start - 1].startsWith('+++ '))) {
    start -= 1
  }
  return { head: lines.slice(0, start).join('\n').trim(), diff: lines.slice(start).join('\n') }
}

function DiffView({ diff }: { diff: string }) {
  return (
    <pre className="max-h-64 overflow-auto p-2 font-mono text-[11.5px] leading-relaxed">
      {diff.split('\n').map((line, index) => {
        const added = line.startsWith('+') && !line.startsWith('+++')
        const removed = line.startsWith('-') && !line.startsWith('---')
        const hunk = line.startsWith('@@')
        return (
          <div
            key={index}
            className={cn(
              'px-1',
              added && 'bg-emerald-500/10 text-emerald-700 dark:text-emerald-400',
              removed && 'bg-destructive/10 text-destructive',
              (hunk || line.startsWith('---') || line.startsWith('+++')) &&
                'font-medium text-sky-700 dark:text-sky-400',
            )}
          >
            {line || ' '}
          </div>
        )
      })}
    </pre>
  )
}

function TodoView({ text }: { text: string }) {
  return (
    <div className="space-y-1 rounded-md bg-muted/50 p-2 text-[12px]">
      {text.split('\n').map((line, index) => {
        const done = line.startsWith('[x]')
        const active = line.startsWith('[~]')
        const pending = line.startsWith('[ ]')
        if (!done && !active && !pending) {
          return (
            <p key={index} className="text-[11px] text-muted-foreground">
              {line}
            </p>
          )
        }
        return (
          <p
            key={index}
            className={cn(
              'font-mono',
              done && 'text-muted-foreground line-through',
              active && 'font-medium text-amber-600 dark:text-amber-400',
            )}
          >
            {line}
          </p>
        )
      })}
    </div>
  )
}

function StatusBadge({ item }: { item: ToolItem }) {
  if (item.status === 'awaiting') {
    return (
      <span className="flex items-center gap-1 text-[11px] font-medium text-amber-600 dark:text-amber-400">
        <ShieldQuestion className="size-3.5" /> 等待确认
      </span>
    )
  }
  if (item.status === 'running') {
    return (
      <span className="flex items-center gap-1 text-[11px] text-muted-foreground">
        <Loader2 className="size-3.5 animate-spin" /> 执行中
      </span>
    )
  }
  if (item.isError) {
    return (
      <span className="flex items-center gap-1 text-[11px] text-destructive">
        <AlertTriangle className="size-3.5" /> 失败
      </span>
    )
  }
  return (
    <span className="flex items-center gap-1 text-[11px] text-emerald-600 dark:text-emerald-400">
      <Check className="size-3.5" /> 完成
    </span>
  )
}

type Props = {
  item: ToolItem
  onApprove: (callId: string, approved: boolean, remember: boolean) => void
}

export function ToolCard({ item, onApprove }: Props) {
  const [open, setOpen] = useState(item.status === 'awaiting' || Boolean(item.isError))
  const [remember, setRemember] = useState(false)

  // 审批到来或失败时自动展开，用户不用先点一下
  useEffect(() => {
    if (item.status === 'awaiting' || item.isError) setOpen(true)
  }, [item.status, item.isError])

  const awaiting = item.status === 'awaiting'
  const result = item.result ?? ''
  const diff = !item.isError && WRITE_TOOLS.has(item.name) ? splitDiff(result) : null
  const isTodo = item.name === 'todo_write' && !item.isError && result !== ''

  return (
    <div
      className={cn(
        'overflow-hidden rounded-xl border bg-card text-card-foreground',
        awaiting && 'border-amber-500/60',
        item.isError && !awaiting && 'border-destructive/40',
      )}
    >
      <button
        type="button"
        onClick={() => setOpen((prev) => !prev)}
        className="flex w-full items-center gap-2 px-3 py-2 text-left hover:bg-muted/40"
      >
        <Wrench className="size-3.5 shrink-0 text-muted-foreground" />
        <span className="shrink-0 font-mono text-xs">{item.name}</span>
        {item.dangerous && (
          <span className="shrink-0 rounded bg-destructive/10 px-1.5 py-0.5 text-[10px] font-medium text-destructive">
            危险命令
          </span>
        )}
        <span className="min-w-0 truncate font-mono text-[11px] text-muted-foreground">
          {argsSummary(item)}
        </span>
        <span className="ml-auto flex shrink-0 items-center gap-2">
          {item.durationMs != null && (
            <span className="text-[11px] tabular-nums text-muted-foreground">{item.durationMs}ms</span>
          )}
          <StatusBadge item={item} />
          {open ? (
            <ChevronDown className="size-3.5 text-muted-foreground" />
          ) : (
            <ChevronRight className="size-3.5 text-muted-foreground" />
          )}
        </span>
      </button>

      {open && (
        <div className="space-y-2 border-t px-3 py-2">
          <div>
            <p className="mb-1 text-[10px] font-medium tracking-wide text-muted-foreground uppercase">参数</p>
            <pre className="max-h-40 overflow-auto rounded-md bg-muted/50 p-2 font-mono text-[11.5px] leading-relaxed whitespace-pre-wrap">
              {JSON.stringify(item.args, null, 2)}
            </pre>
          </div>
          {item.result !== undefined && (
            <div>
              <p className="mb-1 text-[10px] font-medium tracking-wide text-muted-foreground uppercase">结果</p>
              {isTodo ? (
                <TodoView text={result} />
              ) : diff ? (
                <div className="overflow-hidden rounded-md border bg-muted/40">
                  {diff.head && (
                    <p className="border-b px-2 py-1 text-[11px] text-muted-foreground">{diff.head}</p>
                  )}
                  <DiffView diff={diff.diff} />
                </div>
              ) : (
                <pre
                  className={cn(
                    'max-h-64 overflow-auto rounded-md bg-muted/50 p-2 font-mono text-[11.5px] leading-relaxed whitespace-pre-wrap',
                    item.isError && 'text-destructive',
                  )}
                >
                  {result || '（无输出）'}
                </pre>
              )}
            </div>
          )}
        </div>
      )}

      {awaiting && (
        <div className="flex flex-wrap items-center gap-2 border-t border-amber-500/30 bg-amber-500/5 px-3 py-2">
          <span className="text-xs text-amber-700 dark:text-amber-400">
            该工具会执行命令或写入文件，确认后才运行
          </span>
          <label className="ml-auto flex cursor-pointer items-center gap-1.5 text-[11px] text-muted-foreground">
            <input
              type="checkbox"
              checked={remember}
              onChange={(event) => setRemember(event.target.checked)}
              className="size-3.5 accent-amber-500"
            />
            本会话总是允许 {item.name}
          </label>
          <Button size="sm" onClick={() => onApprove(item.callId, true, remember)}>
            允许
          </Button>
          <Button size="sm" variant="outline" onClick={() => onApprove(item.callId, false, false)}>
            拒绝
          </Button>
        </div>
      )}
    </div>
  )
}
