import { BrowserRouter, useRoutes } from 'react-router'

import { PasswordGate } from './components/PasswordGate'
import { TooltipProvider } from './components/ui/tooltip'
import { applicationRoutes } from './routes'
import './styles.css'

function AppRoutes() {
  return useRoutes(applicationRoutes)
}

function App() {
  return (
    <TooltipProvider>
      <BrowserRouter>
        <PasswordGate>
          <AppRoutes />
        </PasswordGate>
      </BrowserRouter>
    </TooltipProvider>
  )
}

export default App
