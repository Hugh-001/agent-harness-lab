import { MessageSquarePlus, Sparkles } from 'lucide-react'

import { Button } from '@/components/ui/button'
import { cn } from '@/lib/utils'
import type { SessionSummary } from '@/types'

function timeLabel(timestamp: number): string {
  const date = new Date(timestamp * 1000)
  const pad = (value: number) => String(value).padStart(2, '0')
  return `${pad(date.getMonth() + 1)}-${pad(date.getDate())} ${pad(date.getHours())}:${pad(date.getMinutes())}`
}

type Props = {
  sessions: SessionSummary[]
  activeId: string | null
  onSelect: (id: string) => void
  onCreate: () => void
}

export function SessionSidebar({ sessions, activeId, onSelect, onCreate }: Props) {
  return (
    <aside className="flex w-64 shrink-0 flex-col border-r bg-sidebar text-sidebar-foreground">
      <div className="flex items-center gap-2 px-4 pt-4 pb-3">
        <span className="flex size-7 items-center justify-center rounded-lg bg-primary text-primary-foreground">
          <Sparkles className="size-4" />
        </span>
        <div className="text-sm font-medium">agent harness</div>
      </div>

      <div className="px-3 pb-3">
        <Button variant="outline" className="w-full justify-start gap-2" onClick={onCreate}>
          <MessageSquarePlus className="size-4" />
          新建会话
        </Button>
      </div>

      <div className="flex-1 overflow-y-auto px-2 pb-3">
        {sessions.length === 0 ? (
          <p className="px-2 py-6 text-xs text-muted-foreground">还没有会话</p>
        ) : (
          <ul className="flex flex-col gap-1">
            {sessions.map((session) => (
              <li key={session.id}>
                <button
                  type="button"
                  onClick={() => onSelect(session.id)}
                  className={cn(
                    'flex w-full flex-col gap-0.5 rounded-lg px-2.5 py-2 text-left transition-colors',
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
              </li>
            ))}
          </ul>
        )}
      </div>
    </aside>
  )
}
