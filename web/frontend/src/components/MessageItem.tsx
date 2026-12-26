import type { Theme } from '@/hooks/useTheme'
import { cn } from '@/lib/utils'
import type { ChatItem } from '@/types'

import { Markdown } from './Markdown'
import { ToolCard } from './ToolCard'

type Props = {
  item: ChatItem
  theme: Theme
  /** 最后一条且正在运行时才显示光标 */
  streaming: boolean
  onApprove: (callId: string, approved: boolean, remember: boolean) => void
}

export function MessageItem({ item, theme, streaming, onApprove }: Props) {
  if (item.kind === 'user') {
    return (
      <div className="flex justify-end">
        <div className="max-w-[85%] rounded-2xl rounded-br-md bg-primary px-3.5 py-2 text-sm whitespace-pre-wrap text-primary-foreground">
          {item.interjected && (
            <span className="mr-1.5 rounded bg-primary-foreground/20 px-1 py-0.5 align-middle text-[10px]">
              插话
            </span>
          )}
          {item.text}
        </div>
      </div>
    )
  }

  if (item.kind === 'assistant') {
    return (
      <div>
        <Markdown text={item.text} theme={theme} />
        {streaming && (
          <span className="ml-0.5 inline-block h-3.5 w-1.5 translate-y-0.5 animate-pulse rounded-sm bg-foreground/60 align-baseline" />
        )}
      </div>
    )
  }

  if (item.kind === 'notice') {
    return (
      <div
        className={cn(
          'self-center px-3 text-xs',
          item.tone === 'error' ? 'text-destructive' : 'text-muted-foreground',
        )}
      >
        {item.text}
      </div>
    )
  }

  return <ToolCard item={item} onApprove={onApprove} />
}
