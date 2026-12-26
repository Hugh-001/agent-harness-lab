import { useEffect, useState } from 'react'
import { CornerDownRight, GitBranch, Send, Square } from 'lucide-react'

import { Button } from '@/components/ui/button'
import { Textarea } from '@/components/ui/textarea'
import type { PermissionMode } from '@/types'

type Props = {
  running: boolean
  mode: PermissionMode
  fork: { runId: string; text: string } | null
  preset: { text: string; id: number } | null
  onSend: (text: string) => void
  onInterject: (text: string) => void
  onFork: (text: string) => void
  onCancelFork: () => void
  onCancel: () => void
}

function hintFor(mode: PermissionMode): string {
  if (mode === 'read_only') return '只读模式：工具只能读取，写操作会被拒绝'
  if (mode === 'accept_edits') return 'Enter 发送 · 文件写入自动执行，命令执行前仍会确认'
  if (mode === 'auto') return 'Enter 发送 · 全放行模式：工具调用不再请求确认'
  return 'Enter 发送 · Shift+Enter 换行 · 执行命令、写文件前会先请求确认'
}

export function Composer({
  running,
  mode,
  fork,
  preset,
  onSend,
  onInterject,
  onFork,
  onCancelFork,
  onCancel,
}: Props) {
  const [text, setText] = useState('')

  // 选中"分叉"后把该轮原文填进来，让用户直接改
  useEffect(() => {
    if (fork) setText(fork.text)
  }, [fork])

  // 点击示例任务：填进输入框，用户可以改完再发
  useEffect(() => {
    if (preset) setText(preset.text)
  }, [preset])

  const submit = () => {
    const value = text.trim()
    if (!value) return
    setText('')
    if (fork) onFork(value)
    else if (running) onInterject(value)
    else onSend(value)
  }

  return (
    <div className="shrink-0 border-t bg-background px-5 pt-3 pb-3">
      {fork && (
        <div className="mx-auto mb-2 flex max-w-3xl items-center gap-2 rounded-md border border-dashed px-3 py-2 text-[11px] text-muted-foreground">
          <GitBranch className="size-3.5 shrink-0" />
          <span className="flex-1">
            将从这一轮之前分叉：历史截到该轮开始，发送后在新会话里用真实模型重跑。
          </span>
          <button type="button" onClick={onCancelFork} className="rounded px-1.5 py-0.5 hover:bg-muted">
            取消
          </button>
        </div>
      )}
      <div className="mx-auto flex max-w-3xl items-end gap-2">
        <Textarea
          value={text}
          onChange={(event) => setText(event.target.value)}
          onKeyDown={(event) => {
            // isComposing：中文输入法选词时的回车不能当发送
            if (event.key === 'Escape' && fork) {
              event.preventDefault()
              onCancelFork()
              return
            }
            if (event.key === 'Enter' && !event.shiftKey && !event.nativeEvent.isComposing) {
              event.preventDefault()
              submit()
            }
          }}
          placeholder={
            fork
              ? '可以修改这一轮的输入，发送后在分叉出的新会话里重跑'
              : running
                ? '补充指令，例如：先别改那个文件，把 tests 也看一下'
                : '描述任务，例如：统计当前目录的代码行数'
          }
          rows={2}
          className="max-h-40 min-h-11 resize-none"
        />
        <Button size="icon" onClick={submit} disabled={!text.trim()} title={fork ? '分叉并重跑' : running ? '插入当前任务（下一轮生效）' : '发送'}>
          {fork ? <GitBranch className="size-4" /> : running ? <CornerDownRight className="size-4" /> : <Send className="size-4" />}
        </Button>
        {running && !fork && (
          <Button variant="outline" size="icon" onClick={onCancel} title="取消本轮">
            <Square className="size-3.5" />
          </Button>
        )}
      </div>
      <p className="mx-auto mt-2 max-w-3xl text-[11px] text-muted-foreground">
        {fork
          ? 'Enter 分叉重跑 · Esc 取消'
          : running
            ? 'Enter 插入当前任务（下一轮开始前生效）· Shift+Enter 换行'
            : hintFor(mode)}
      </p>
    </div>
  )
}
