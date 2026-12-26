import { useState } from 'react'
import { Check, Copy } from 'lucide-react'
import { PrismLight as SyntaxHighlighter } from 'react-syntax-highlighter'
import bash from 'react-syntax-highlighter/dist/esm/languages/prism/bash'
import css from 'react-syntax-highlighter/dist/esm/languages/prism/css'
import diff from 'react-syntax-highlighter/dist/esm/languages/prism/diff'
import javascript from 'react-syntax-highlighter/dist/esm/languages/prism/javascript'
import json from 'react-syntax-highlighter/dist/esm/languages/prism/json'
import jsx from 'react-syntax-highlighter/dist/esm/languages/prism/jsx'
import markdown from 'react-syntax-highlighter/dist/esm/languages/prism/markdown'
import python from 'react-syntax-highlighter/dist/esm/languages/prism/python'
import sql from 'react-syntax-highlighter/dist/esm/languages/prism/sql'
import tsx from 'react-syntax-highlighter/dist/esm/languages/prism/tsx'
import typescript from 'react-syntax-highlighter/dist/esm/languages/prism/typescript'
import yaml from 'react-syntax-highlighter/dist/esm/languages/prism/yaml'
import oneDark from 'react-syntax-highlighter/dist/esm/styles/prism/one-dark'
import oneLight from 'react-syntax-highlighter/dist/esm/styles/prism/one-light'

import type { Theme } from '@/hooks/useTheme'

/**
 * 只注册常见语言：PrismLight 按需打包，全量语法会让产物大好几倍。
 * 不在表里的语言退化成纯文本，不做高亮也不报错。
 */
const GRAMMARS: Record<string, unknown> = {
  bash,
  css,
  diff,
  javascript,
  js: javascript,
  json,
  jsx,
  markdown,
  md: markdown,
  python,
  py: python,
  sql,
  tsx,
  typescript,
  ts: typescript,
  yaml,
  yml: yaml,
}

for (const [name, grammar] of Object.entries(GRAMMARS)) {
  SyntaxHighlighter.registerLanguage(name, grammar as never)
}

type Props = {
  code: string
  language: string
  theme: Theme
}

export function CodeBlock({ code, language, theme }: Props) {
  const [copied, setCopied] = useState(false)
  const label = language || 'text'
  const supported = label.toLowerCase() in GRAMMARS

  const copy = async () => {
    try {
      await navigator.clipboard.writeText(code)
      setCopied(true)
      setTimeout(() => setCopied(false), 1500)
    } catch {
      // 非 https / 无剪贴板权限时静默失败，不打断阅读
    }
  }

  return (
    <div className="my-3 overflow-hidden rounded-lg border bg-muted/20">
      <div className="flex items-center gap-2 border-b bg-muted/40 px-3 py-1.5">
        <span className="font-mono text-[10.5px] tracking-wide text-muted-foreground">{label}</span>
        <button
          type="button"
          onClick={copy}
          className="ml-auto flex items-center gap-1 rounded px-1 py-0.5 text-[10.5px] text-muted-foreground transition-colors hover:bg-muted hover:text-foreground"
        >
          {copied ? <Check className="size-3" /> : <Copy className="size-3" />}
          {copied ? '已复制' : '复制'}
        </button>
      </div>
      <SyntaxHighlighter
        {...(supported ? { language: label.toLowerCase() } : {})}
        style={theme === 'dark' ? oneDark : oneLight}
        customStyle={{
          margin: 0,
          padding: '0.75rem',
          background: 'transparent',
          fontSize: '12.5px',
          lineHeight: 1.6,
          overflowX: 'auto',
        }}
        codeTagProps={{ style: { fontFamily: 'ui-monospace, SFMono-Regular, Menlo, monospace' }}
        }
      >
        {code}
      </SyntaxHighlighter>
    </div>
  )
}
