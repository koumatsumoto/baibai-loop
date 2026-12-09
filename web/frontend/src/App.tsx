import { lazy } from 'react'
import { BrowserRouter, Route, Routes } from 'react-router'

import { AppLayout } from './components/AppLayout'
import { PasswordGate } from './components/PasswordGate'
import { TooltipProvider } from './components/ui/tooltip'
import './styles.css'

const DashboardPage = lazy(() => import('./pages/DashboardPage').then((module) => ({ default: module.DashboardPage })))
const ProposalPage = lazy(() => import('./pages/LatestJPProposalPage').then((module) => ({ default: module.ProposalPage })))
const USProposalPage = lazy(() => import('./pages/USProposalPage').then((module) => ({ default: module.USProposalPage })))
const OpportunityPage = lazy(() => import('./pages/OpportunityPage').then((module) => ({ default: module.OpportunityPage })))

function App() {
  return (
    <TooltipProvider>
      <BrowserRouter>
        <PasswordGate>
          <Routes>
            <Route element={<AppLayout />}>
              <Route path="/" element={<DashboardPage />} />
              <Route path="/proposal" element={<ProposalPage />} />
              <Route path="/us-proposal" element={<USProposalPage />} />
              <Route path="/opportunities/:market" element={<OpportunityPage />} />
              <Route path="*" element={<main className="p-6">ページが見つかりません。</main>} />
            </Route>
          </Routes>
        </PasswordGate>
      </BrowserRouter>
    </TooltipProvider>
  )
}

export default App
