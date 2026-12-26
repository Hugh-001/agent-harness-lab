// react-syntax-highlighter 的 languages / styles 子路径没有类型声明，按 ESM 路径引入时补一下
declare module 'react-syntax-highlighter/dist/esm/languages/prism/*' {
  const grammar: any
  export default grammar
}

declare module 'react-syntax-highlighter/dist/esm/styles/prism/*' {
  const style: any
  export default style
}
