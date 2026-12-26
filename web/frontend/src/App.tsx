import { useEffect, useRef, useState } from 'react'
import { Moon, PanelRight, Sparkles, Sun, X } from 'lucide-react'

import { Composer } from '@/components/Composer'
import { MessageItem } from '@/components/MessageItem'
import { SessionSidebar } from '@/components/SessionSidebar'
import { TracePanel } from '@/components/TracePanel'
import { Button } from '@/components/ui/button'
import { useChat } from '@/hooks/useChat'
import { useTheme } from '@/hooks/useTheme'
import { useTrace } from '@/hooks/useTrace'

function EmptyState() {
  return (
    <div className="mx-auto mt-24 max-w-sm text-center">
      <div className="mx-auto mb-4 flex size-11 items-center justify-center rounded-xl border bg-card">
        <Sparkles className="size-5 text-muted-foreground" />
      </div>
      <h2 className="text-base font-medium">让 agent 替你动手</h2>
      <p className="mt-1.5 text-sm text-muted-foreground">
        描述任务，它会调用工具执行；涉及执行命令或写文件时会先向你确认。
      </p>
    </div>
  )
}

export default function App() {
  const chat = useChat()
  const { theme, toggle } = useTheme()
  const [traceOpen, setTraceOpen] = useState(false)
  // 选中"分叉"后，先把该轮原文填进输入框让用户改，确认后才真正发起
  const [forkTarget, setForkTarget] = useState<{ runId: string; text: string } | null>(null)
  const trace = useTrace(chat.sessionId, traceOpen, chat.running)

  const scrollRef = useRef<HTMLDivElement>(null)
  // 只有用户本来就在底部时才自动跟随，避免翻看历史时被强行拽回
  const stick = useRef(true)

  useEffect(() => {
    const element = scrollRef.current
    if (element && stick.current) element.scrollTop = element.scrollHeight
  }, [chat.items, chat.running])

  const lastIndex = chat.items.length - 1

  return (
    <div className="flex h-screen overflow-hidden bg-background text-foreground">
      <SessionSidebar
        sessions={chat.sessions}
        activeId={chat.sessionId}
        onSelect={(id) => void chat.open(id)}
        onCreate={() => void chat.create()}
      />

      <div className="flex min-w-0 flex-1 flex-col">
        <header className="flex h-14 shrink-0 items-center gap-2 border-b px-5">
          <h1 className="truncate text-sm font-medium">{chat.title}</h1>
          {chat.running && (
            <span className="flex shrink-0 items-center gap-1.5 text-[11px] text-emerald-600 dark:text-emerald-400">
              <span className="size-1.5 animate-pulse rounded-full bg-emerald-500" />
              运行中
            </span>
          )}
          <div className="ml-auto flex items-center gap-1">
            <Button
              variant={traceOpen ? 'secondary' : 'ghost'}
              size="icon-sm"
              onClick={() => setTraceOpen((prev) => !prev)}
              title={traceOpen ? '收起运行轨迹' : '展开运行轨迹'}
            >
              <PanelRight className="size-4" />
            </Button>
            <Button
              variant="ghost"
              size="icon-sm"
              onClick={toggle}
              title={theme === 'dark' ? '切换到明亮风格' : '切换到黑暗风格'}
            >
              {theme === 'dark' ? <Sun className="size-4" /> : <Moon className="size-4" />}
            </Button>
          </div>
        </header>

        {chat.error && (
          <div className="flex items-center gap-2 border-b border-destructive/30 bg-destructive/10 px-5 py-2 text-xs text-destructive">
            <span className="min-w-0 flex-1 truncate">{chat.error}</span>
            <button type="button" onClick={chat.dismissError} className="shrink-0">
              <X className="size-3.5" />
            </button>
          </div>
        )}

        <div
          ref={scrollRef}
          onScroll={(event) => {
            const element = event.currentTarget
            stick.current = element.scrollHeight - element.scrollTop - element.clientHeight < 120
          }}
          className="flex-1 overflow-y-auto"
        >
          <div className="mx-auto flex max-w-3xl flex-col gap-4 px-5 py-6">
            {chat.items.length === 0 ? (
              <EmptyState />
            ) : (
              chat.items.map((item, index) => (
                <MessageItem
                  key={item.id}
                  item={item}
                  theme={theme}
                  streaming={chat.running && index === lastIndex}
                  onApprove={(callId, approved, remember) =>
                    void chat.approve(callId, approved, remember)
                  }
                />
              ))
            )}
          </div>
        </div>

        <Composer
          running={chat.running}
          fork={forkTarget}
          onSend={(text) => void chat.send(text)}
          onInterject={(text) => void chat.interject(text)}
          onFork={(text) => {
            if (!forkTarget) return
            void chat.forkRun(forkTarget.runId, text)
            setForkTarget(null)
          }}
          onCancelFork={() => setForkTarget(null)}
          onCancel={() => void chat.cancel()}
        />
      </div>

      {traceOpen && (
        <TracePanel
          runs={trace.runs}
          active={trace.active}
          loading={trace.loading}
          onSelectRun={trace.select}
          onReplay={(runId) => void chat.replayRun(runId)}
          onFork={(runId, text) => setForkTarget({ runId, text: text ?? '' })}
          onClose={() => setTraceOpen(false)}
        />
      )}
    </div>
  )
}
