import React from 'react'
import ReactDOM from 'react-dom/client'
import App from './App'
import './styles.css'
// 设计层必须**在 styles.css 之后**：它只改"表面"（配色/字阶/细线/编号/墨块），
// 靠后者覆盖同优先级规则。顺序反了会整层失效，而且不报错。
import './rhine.css'

ReactDOM.createRoot(document.getElementById('root')!).render(
  <React.StrictMode>
    <App />
  </React.StrictMode>,
)
