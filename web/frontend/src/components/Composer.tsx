import { useState } from 'react'
import { Send, Square } from 'lucide-react'

import { Button } from '@/components/ui/button'
import { Textarea } from '@/components/ui/textarea'

type Props = {
  running: boolean
  onSend: (text: string) => void
  onCancel: () => void
}

export function Composer({ running, onSend, onCancel }: Props) {
  const [text, setText] = useState('')

  const submit = () => {
    const value = text.trim()
    if (!value || running) return
    setText('')
    onSend(value)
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
          placeholder={running ? 'agent 正在执行…' : '描述任务，例如：统计当前目录的代码行数'}
          disabled={running}
          rows={2}
          className="max-h-40 min-h-11 resize-none"
        />
        {running ? (
          <Button variant="outline" size="icon" onClick={onCancel} title="取消本轮">
            <Square className="size-3.5" />
          </Button>
        ) : (
          <Button size="icon" onClick={submit} disabled={!text.trim()} title="发送">
            <Send className="size-4" />
          </Button>
        )}
      </div>
      <p className="mx-auto mt-2 max-w-3xl text-[11px] text-muted-foreground">
        Enter 发送 · Shift+Enter 换行 · 执行命令、写文件前会先请求确认
      </p>
    </div>
  )
}
