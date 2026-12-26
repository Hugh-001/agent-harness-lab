import ReactMarkdown from 'react-markdown'
import remarkGfm from 'remark-gfm'

import type { Theme } from '@/hooks/useTheme'

import { CodeBlock } from './CodeBlock'

type Props = {
  text: string
  theme: Theme
}

/**
 * 回答按 Markdown 渲染：表格、列表、行内代码、代码块。
 *
 * 流式输出时未闭合的代码围栏会被当成代码块先渲染出来，
 * 视觉上有轻微跳变，但比"流式时纯文本、结束后再换成 Markdown"的整段闪要好。
 */
export function Markdown({ text, theme }: Props) {
  return (
    <div
      className="min-w-0 text-sm leading-relaxed break-words
        [&_a]:text-primary [&_a]:underline [&_a]:underline-offset-2
        [&_blockquote]:border-l-2 [&_blockquote]:border-border [&_blockquote]:pl-3 [&_blockquote]:text-muted-foreground
        [&_h1]:mt-4 [&_h1]:mb-1.5 [&_h1]:text-base [&_h1]:font-semibold
        [&_h2]:mt-3 [&_h2]:mb-1 [&_h2]:text-[15px] [&_h2]:font-semibold
        [&_h3]:mt-3 [&_h3]:mb-1 [&_h3]:text-sm [&_h3]:font-semibold
        [&_hr]:my-3 [&_hr]:border-border
        [&_li]:my-0.5
        [&_ol]:my-2 [&_ol]:list-decimal [&_ol]:pl-5
        [&_p]:my-2 [&_p]:whitespace-pre-wrap
        [&_strong]:font-semibold
        [&_ul]:my-2 [&_ul]:list-disc [&_ul]:pl-5"
    >
      <ReactMarkdown
        remarkPlugins={[remarkGfm]}
        components={{
          // pre 只负责分组，真正的外壳交给 CodeBlock（自己带边框和复制按钮）
          pre: ({ children }) => <>{children}</>,
          code: ({ className, children }) => {
            const raw = String(children ?? '')
            const match = /language-([\w+-]+)/.exec(className ?? '')
            const isBlock = Boolean(match) || raw.includes('\n')
            if (!isBlock) {
              return (
                <code className="rounded bg-muted px-1 py-0.5 font-mono text-[0.9em] [overflow-wrap:anywhere]">
                  {children}
                </code>
              )
            }
            return <CodeBlock code={raw.replace(/\n$/, '')} language={match?.[1] ?? ''} theme={theme} />
          },
          a: ({ href, children }) => (
            <a href={href} target="_blank" rel="noreferrer">
              {children}
            </a>
          ),
          table: ({ children }) => (
            <div className="my-3 overflow-x-auto">
              <table className="w-full border-collapse text-xs [&_td]:border [&_td]:border-border [&_td]:px-2 [&_td]:py-1 [&_th]:border [&_th]:border-border [&_th]:bg-muted/50 [&_th]:px-2 [&_th]:py-1 [&_th]:text-left [&_th]:font-medium">
                {children}
              </table>
            </div>
          ),
        }}
      >
        {text}
      </ReactMarkdown>
    </div>
  )
}
