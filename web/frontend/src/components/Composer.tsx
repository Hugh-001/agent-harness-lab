import { useState } from 'react'
import { CornerDownRight, Send, Square } from 'lucide-react'

import { Button } from '@/components/ui/button'
import { Textarea } from '@/components/ui/textarea'

type Props = {
  running: boolean
  onSend: (text: string) => void
  onInterject: (text: string) => void
  onCancel: () => void
}

export function Composer({ running, onSend, onInterject, onCancel }: Props) {
  const [text, setText] = useState('')

  const submit = () => {
    const value = text.trim()
    if (!value) return
    setText('')
    // 运行中发送 = 给当前任务补充指令，而不是排队一个新任务
    if (running) onInterject(value)
    else onSend(value)
  }

  return (
    <div className="shrink-0 border-t bg-background px-5 pt-3 pb-3">
      <div className="mx-auto flex max-w-3xl items-end gap-2">
        <Textarea
          value={text}
          onChange={(event) => setText(event.target.value)}
          onKeyDown={(event) => {
            // isComposing：中文输入法选词时的回车不能当发送
            if (event.key === 'Enter' && !event.shiftKey && !event.nativeEvent.isComposing) {
              event.preventDefault()
              submit()
            }
          }}
          placeholder={
            running
              ? '补充指令，例如：先别改那个文件，把 tests 也看一下'
              : '描述任务，例如：统计当前目录的代码行数'
          }
          rows={2}
          className="max-h-40 min-h-11 resize-none"
        />
        <Button
          size="icon"
          onClick={submit}
          disabled={!text.trim()}
          title={running ? '插入当前任务（下一轮生效）' : '发送'}
        >
          {running ? <CornerDownRight className="size-4" /> : <Send className="size-4" />}
        </Button>
        {running && (
          <Button variant="outline" size="icon" onClick={onCancel} title="取消本轮">
            <Square className="size-3.5" />
          </Button>
        )}
      </div>
      <p className="mx-auto mt-2 max-w-3xl text-[11px] text-muted-foreground">
        {running
          ? 'Enter 插入当前任务（下一轮开始前生效）· Shift+Enter 换行'
          : 'Enter 发送 · Shift+Enter 换行 · 执行命令、写文件前会先请求确认'}
      </p>
    </div>
  )
}
