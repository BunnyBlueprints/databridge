import { lazy, Suspense } from 'react'
import { BrowserRouter, Navigate, Route, Routes } from 'react-router-dom'
import { AppShell } from './components/layout/AppShell'
import { WorkspaceProvider } from './components/layout/WorkspaceContext'

const DashboardPage = lazy(() =>
  import('./pages/DashboardPage').then((m) => ({ default: m.DashboardPage })),
)
const ConnectionsPage = lazy(() =>
  import('./pages/ConnectionsPage').then((m) => ({
    default: m.ConnectionsPage,
  })),
)
const DataExplorerPage = lazy(() =>
  import('./pages/DataExplorerPage').then((m) => ({
    default: m.DataExplorerPage,
  })),
)
const MappingStudioPage = lazy(() =>
  import('./pages/MappingStudioPage').then((m) => ({
    default: m.MappingStudioPage,
  })),
)
const PipelinesPage = lazy(() =>
  import('./pages/PipelinesPage').then((m) => ({ default: m.PipelinesPage })),
)
const SchedulesPage = lazy(() =>
  import('./pages/SchedulesPage').then((m) => ({ default: m.SchedulesPage })),
)
const RunMonitoringPage = lazy(() =>
  import('./pages/RunMonitoringPage').then((m) => ({
    default: m.RunMonitoringPage,
  })),
)
const PipelineRunDetailView = lazy(() =>
  import('./pages/PipelineRunDetailView').then((m) => ({
    default: m.PipelineRunDetailView,
  })),
)
const SettingsPage = lazy(() =>
  import('./pages/SettingsPage').then((m) => ({ default: m.SettingsPage })),
)

function RouteFallback() {
  return (
    <div
      role="status"
      aria-live="polite"
      className="flex min-h-[240px] items-center justify-center text-xs text-zinc-500 dark:text-zinc-400"
    >
      Loading view…
    </div>
  )
}

function App() {
  return (
    <BrowserRouter>
      <WorkspaceProvider>
        <AppShell>
          <Suspense fallback={<RouteFallback />}>
            <Routes>
              <Route path="/" element={<DashboardPage />} />
              <Route path="/connections" element={<ConnectionsPage />} />
              <Route path="/data-explorer" element={<DataExplorerPage />} />
              <Route path="/mapping-studio" element={<MappingStudioPage />} />
              <Route path="/pipelines" element={<PipelinesPage />} />
              <Route path="/pipelines/new" element={<PipelinesPage />} />
              <Route
                path="/pipelines/:pipelineId"
                element={<PipelinesPage />}
              />
              <Route
                path="/pipelines/:pipelineId/edit"
                element={<PipelinesPage />}
              />
              <Route path="/schedules" element={<SchedulesPage />} />
              <Route path="/runs" element={<RunMonitoringPage />} />
              <Route path="/runs/:runId" element={<PipelineRunDetailView />} />
              <Route path="/activity-logs" element={<RunMonitoringPage />} />
              <Route path="/settings" element={<SettingsPage />} />
              <Route path="/sync-jobs" element={<Navigate to="/runs" replace />} />
              <Route
                path="/sync-jobs/new"
                element={<Navigate to="/pipelines/new" replace />}
              />
              <Route
                path="/transformations"
                element={<Navigate to="/mapping-studio" replace />}
              />
              <Route path="*" element={<Navigate to="/" replace />} />
            </Routes>
          </Suspense>
        </AppShell>
      </WorkspaceProvider>
    </BrowserRouter>
  )
}

export default App
