import { useEffect, useRef, useState } from 'react'
import { Download, Moon, PanelRight, ShieldCheck, Sparkles, Sun, X } from 'lucide-react'

import { Composer } from '@/components/Composer'
import { MessageItem } from '@/components/MessageItem'
import { SessionSidebar } from '@/components/SessionSidebar'
import { TracePanel } from '@/components/TracePanel'
import { Button } from '@/components/ui/button'
import { useChat } from '@/hooks/useChat'
import { useTheme } from '@/hooks/useTheme'
import { useTrace } from '@/hooks/useTrace'
import type { PermissionMode } from '@/types'

const MODE_OPTIONS: { value: PermissionMode; label: string; hint: string }[] = [
  { value: 'read_only', label: '只读', hint: '只允许读取文件与抓网页，写操作直接拒绝' },
  { value: 'default', label: '需确认', hint: '写文件与执行命令前逐条确认' },
  { value: 'accept_edits', label: '接受编辑', hint: '文件写入自动放行，命令仍需确认' },
  { value: 'auto', label: '全放行', hint: '所有工具直接执行，不再确认' },
]

const SAMPLE_TASKS = [
  '看下这个仓库怎么跑测试',
  '把 README 里讲权限的那一节改清楚',
  '抓一个网页，帮我整理要点',
]

function EmptyState({ onPick }: { onPick: (text: string) => void }) {
  return (
    <div className="mx-auto mt-24 max-w-md text-center">
      <div className="mx-auto mb-4 flex size-11 items-center justify-center rounded-xl border bg-card">
        <Sparkles className="size-5 text-muted-foreground" />
      </div>
      <h2 className="text-base font-medium">让 agent 替你动手</h2>
      <p className="mt-1.5 text-sm text-muted-foreground">
        描述任务，它会调用工具执行；写文件和执行命令按当前权限模式处理。
      </p>
      <div className="mt-5 flex flex-wrap justify-center gap-1.5">
        {SAMPLE_TASKS.map((text) => (
          <button
            key={text}
            type="button"
            onClick={() => onPick(text)}
            className="rounded-full border px-2.5 py-1 text-[11px] text-muted-foreground transition-colors hover:bg-muted hover:text-foreground"
          >
            {text}
          </button>
        ))}
      </div>
    </div>
  )
}

export default function App() {
  const chat = useChat()
  const { theme, toggle } = useTheme()
  const [traceOpen, setTraceOpen] = useState(false)
  // 选中"分叉"后，先把该轮原文填进输入框让用户改，确认后才真正发起
  const [forkTarget, setForkTarget] = useState<{ runId: string; text: string } | null>(null)
  // 点击示例任务后把文本塞进输入框，id 变化触发 Composer 更新
  const [preset, setPreset] = useState<{ text: string; id: number } | null>(null)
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
        onSearch={(q) => void chat.search(q)}
        onRename={(id, title) => void chat.rename(id, title)}
        onDelete={(id) => void chat.remove(id)}
        onInitAgents={chat.initAgents}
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
          {(chat.running || chat.stats.turns > 0) && (
            <span className="shrink-0 text-[11px] tabular-nums text-muted-foreground">
              第 {chat.stats.turns} 轮
              {chat.stats.tokens > 0 ? ` · ${chat.stats.tokens} tokens` : ''}
            </span>
          )}
          <div className="ml-auto flex items-center gap-1">
            {chat.exportUrl && (
              <a
                href={chat.exportUrl}
                download
                title="导出为 Markdown"
                className="inline-flex h-7 items-center gap-1 rounded-md px-2 text-[11px] text-muted-foreground transition-colors hover:bg-muted hover:text-foreground"
              >
                <Download className="size-3.5" />
                导出
              </a>
            )}
            <label
              className="flex items-center gap-1 rounded-md border bg-background px-1.5 py-1 text-[11px] text-muted-foreground transition-colors hover:bg-muted/60 has-[select:disabled]:opacity-50"
              title={MODE_OPTIONS.find((option) => option.value === chat.mode)?.hint}
            >
              <ShieldCheck className="size-3.5" />
              <select
                value={chat.mode}
                onChange={(event) => chat.setMode(event.target.value as PermissionMode)}
                disabled={chat.running}
                className="cursor-pointer bg-transparent text-[11px] outline-none disabled:cursor-not-allowed"
              >
                {MODE_OPTIONS.map((option) => (
                  <option key={option.value} value={option.value}>
                    {option.label}
                  </option>
                ))}
              </select>
            </label>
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

        {chat.notice && (
          <div className="flex items-center gap-2 border-b bg-emerald-500/10 px-5 py-2 text-xs text-emerald-700 dark:text-emerald-400">
            <span className="min-w-0 flex-1 truncate">{chat.notice}</span>
            <button type="button" onClick={chat.dismissNotice} className="shrink-0">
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
              <EmptyState onPick={(text) => setPreset({ text, id: Date.now() })} />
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
          mode={chat.mode}
          fork={forkTarget}
          preset={preset}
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
