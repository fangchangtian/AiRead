import { StrictMode } from 'react'
import { createRoot } from 'react-dom/client'
import { RouterRoot } from './app/RouterRoot'
import './shared/styles/workspace.css'

createRoot(document.getElementById('root')!).render(
  <StrictMode>
    <RouterRoot />
  </StrictMode>,
)
