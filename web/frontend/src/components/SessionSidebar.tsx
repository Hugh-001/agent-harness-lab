import { useState } from 'react'
import { FileCode2, MessageSquarePlus, Pencil, Sparkles, Trash2 } from 'lucide-react'

import { Button } from '@/components/ui/button'
import { cn } from '@/lib/utils'
import type { SessionSummary } from '@/types'

function timeLabel(timestamp: number): string {
  const date = new Date(timestamp * 1000)
  const pad = (value: number) => String(value).padStart(2, '0')
  return `${pad(date.getMonth() + 1)}-${pad(date.getDate())} ${pad(date.getHours())}:${pad(date.getMinutes())}`
}

type InitResult = 'ok' | 'exists' | 'error'

type Props = {
  sessions: SessionSummary[]
  activeId: string | null
  onSelect: (id: string) => void
  onCreate: () => void
  onSearch: (q: string) => void
  onRename: (id: string, title: string) => void
  onDelete: (id: string) => void
  onInitAgents: (overwrite: boolean) => Promise<InitResult>
}

export function SessionSidebar({
  sessions,
  activeId,
  onSelect,
  onCreate,
  onSearch,
  onRename,
  onDelete,
  onInitAgents,
}: Props) {
  const [query, setQuery] = useState('')
  const [editingId, setEditingId] = useState<string | null>(null)
  const [draft, setDraft] = useState('')
  const [pendingDelete, setPendingDelete] = useState<string | null>(null)
  const [initState, setInitState] = useState<'idle' | 'busy' | 'exists'>('idle')
  const [initMessage, setInitMessage] = useState<string | null>(null)

  const runInit = async (overwrite: boolean) => {
    setInitMessage(null)
    setInitState('busy')
    const result = await onInitAgents(overwrite)
    if (result === 'exists') {
      setInitState('exists')
      return
    }
    setInitState('idle')
    if (result === 'ok') setInitMessage('已生成，新建会话后生效')
  }

  return (
    <aside className="flex w-64 shrink-0 flex-col border-r bg-sidebar text-sidebar-foreground">
      <div className="flex items-center gap-2 px-4 pt-4 pb-3">
        <span className="flex size-7 items-center justify-center rounded-lg bg-primary text-primary-foreground">
          <Sparkles className="size-4" />
        </span>
        <div className="text-sm font-medium">agent harness</div>
      </div>

      <div className="px-3 pb-2">
        <Button variant="outline" className="w-full justify-start gap-2" onClick={onCreate}>
          <MessageSquarePlus className="size-4" />
          新建会话
        </Button>
      </div>

      <div className="px-3 pb-3">
        <input
          value={query}
          onChange={(event) => {
            const value = event.target.value
            setQuery(value)
            onSearch(value)
          }}
          placeholder="搜索标题或内容"
          className="h-8 w-full rounded-md border bg-background px-2 text-xs text-foreground outline-none placeholder:text-muted-foreground focus:ring-1 focus:ring-ring"
        />
      </div>

      <div className="flex-1 overflow-y-auto px-2 pb-3">
        {sessions.length === 0 ? (
          <p className="px-2 py-6 text-xs text-muted-foreground">
            {query ? '没有匹配的会话' : '还没有会话'}
          </p>
        ) : (
          <ul className="flex flex-col gap-1">
            {sessions.map((session) => (
              <li key={session.id}>
                {pendingDelete === session.id ? (
                  <div className="flex items-center gap-1.5 rounded-lg border border-destructive/40 bg-destructive/5 px-2.5 py-2 text-[11px]">
                    <span className="flex-1 text-destructive">删除该会话？</span>
                    <button
                      type="button"
                      onClick={() => {
                        setPendingDelete(null)
                        onDelete(session.id)
                      }}
                      className="rounded bg-destructive px-1.5 py-0.5 font-medium text-white"
                    >
                      删除
                    </button>
                    <button
                      type="button"
                      onClick={() => setPendingDelete(null)}
                      className="rounded px-1.5 py-0.5 text-muted-foreground hover:bg-muted"
                    >
                      取消
                    </button>
                  </div>
                ) : editingId === session.id ? (
                  <div className="px-1 py-1">
                    <input
                      autoFocus
                      value={draft}
                      onChange={(event) => setDraft(event.target.value)}
                      onKeyDown={(event) => {
                        if (event.key === 'Enter') {
                          setEditingId(null)
                          onRename(session.id, draft)
                        }
                        if (event.key === 'Escape') setEditingId(null)
                      }}
                      onBlur={() => setEditingId(null)}
                      className="w-full rounded-md border bg-background px-2 py-1.5 text-[13px] outline-none focus:ring-1 focus:ring-ring"
                    />
                  </div>
                ) : (
                  <div className="group relative">
                    <button
                      type="button"
                      onClick={() => onSelect(session.id)}
                      className={cn(
                        'flex w-full flex-col gap-0.5 rounded-lg py-2 pr-11 pl-2.5 text-left transition-colors',
                        session.id === activeId
                          ? 'bg-sidebar-accent text-sidebar-accent-foreground'
                          : 'hover:bg-muted/60',
                      )}
                    >
                      <span className="flex items-center gap-1.5">
                        {session.running && (
                          <span className="size-1.5 shrink-0 animate-pulse rounded-full bg-emerald-500" />
                        )}
                        <span className="truncate text-[13px]">{session.title}</span>
                      </span>
                      <span className="text-[11px] text-muted-foreground">
                        {timeLabel(session.updated_at)} · {session.messages} 条消息
                      </span>
                    </button>
                    <span className="absolute top-1 right-1 flex gap-0.5 opacity-0 transition-opacity group-hover:opacity-100 focus-within:opacity-100">
                      <button
                        type="button"
                        title="重命名"
                        onClick={() => {
                          setEditingId(session.id)
                          setDraft(session.title)
                        }}
                        className="rounded p-1 text-muted-foreground hover:bg-muted hover:text-foreground"
                      >
                        <Pencil className="size-3" />
                      </button>
                      <button
                        type="button"
                        title="删除"
                        onClick={() => setPendingDelete(session.id)}
                        className="rounded p-1 text-muted-foreground hover:bg-destructive/10 hover:text-destructive"
                      >
                        <Trash2 className="size-3" />
                      </button>
                    </span>
                  </div>
                )}
              </li>
            ))}
          </ul>
        )}
      </div>

      <div className="border-t px-3 py-3">
        {initState === 'exists' ? (
          <div className="rounded-lg border border-amber-500/40 bg-amber-500/5 px-2.5 py-2 text-[11px]">
            <p className="mb-1.5 text-amber-700 dark:text-amber-400">AGENTS.md 已存在，覆盖？</p>
            <div className="flex gap-1.5">
              <button
                type="button"
                onClick={() => void runInit(true)}
                className="rounded bg-amber-500 px-1.5 py-0.5 font-medium text-white"
              >
                覆盖
              </button>
              <button
                type="button"
                onClick={() => setInitState('idle')}
                className="rounded px-1.5 py-0.5 text-muted-foreground hover:bg-muted"
              >
                取消
              </button>
            </div>
          </div>
        ) : (
          <button
            type="button"
            disabled={initState === 'busy'}
            onClick={() => void runInit(false)}
            className="flex w-full items-center gap-2 rounded-lg px-2.5 py-2 text-[12px] text-muted-foreground transition-colors hover:bg-muted/60 hover:text-foreground disabled:opacity-50"
          >
            <FileCode2 className="size-4" />
            {initState === 'busy' ? '生成中…' : '生成 AGENTS.md 初稿'}
          </button>
        )}
        {initMessage && (
          <p className="mt-1.5 px-1 text-[11px] text-emerald-600 dark:text-emerald-400">{initMessage}</p>
        )}
      </div>
    </aside>
  )
}
