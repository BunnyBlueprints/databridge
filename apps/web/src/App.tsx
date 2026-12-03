import { lazy, Suspense } from 'react'
import { BrowserRouter, Navigate, Route, Routes } from 'react-router-dom'
import { AuthProvider } from './components/auth/AuthContext.tsx'
import { ProtectedRoute } from './components/auth/ProtectedRoute.tsx'
import { AppShell } from './components/layout/AppShell.tsx'
import { WorkspaceProvider } from './components/layout/WorkspaceContext.tsx'
import { PERMISSIONS } from './types/auth.ts'

const LoginPage = lazy(() =>
  import('./pages/LoginPage').then((m) => ({ default: m.LoginPage })),
)
const ChangePasswordPage = lazy(() =>
  import('./pages/ChangePasswordPage').then((m) => ({
    default: m.ChangePasswordPage,
  })),
)
const UserManagementPage = lazy(() =>
  import('./pages/UserManagementPage').then((m) => ({
    default: m.UserManagementPage,
  })),
)
const SecurityAuditPage = lazy(() =>
  import('./pages/SecurityAuditPage').then((m) => ({
    default: m.SecurityAuditPage,
  })),
)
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

function AuthenticatedLayoutRoutes() {
  return (
    <ProtectedRoute>
      <AppShell>
        <Suspense fallback={<RouteFallback />}>
          <Routes>
            <Route path="/" element={<DashboardPage />} />
            <Route path="/connections" element={<ConnectionsPage />} />
            <Route path="/data-explorer" element={<DataExplorerPage />} />
            <Route path="/mapping-studio" element={<MappingStudioPage />} />
            <Route path="/pipelines" element={<PipelinesPage />} />
            <Route
              path="/pipelines/new"
              element={
                <ProtectedRoute requiredPermission={PERMISSIONS.PIPELINES_WRITE}>
                  <PipelinesPage />
                </ProtectedRoute>
              }
            />
            <Route path="/pipelines/:pipelineId" element={<PipelinesPage />} />
            <Route
              path="/pipelines/:pipelineId/edit"
              element={
                <ProtectedRoute requiredPermission={PERMISSIONS.PIPELINES_WRITE}>
                  <PipelinesPage />
                </ProtectedRoute>
              }
            />
            <Route path="/schedules" element={<SchedulesPage />} />
            <Route path="/runs" element={<RunMonitoringPage />} />
            <Route path="/runs/:runId" element={<PipelineRunDetailView />} />
            <Route path="/activity-logs" element={<RunMonitoringPage />} />
            <Route path="/settings" element={<SettingsPage />} />
            <Route
              path="/admin/users"
              element={
                <ProtectedRoute requiredPermission={PERMISSIONS.USERS_MANAGE}>
                  <UserManagementPage />
                </ProtectedRoute>
              }
            />
            <Route
              path="/admin/audit"
              element={
                <ProtectedRoute requiredPermission={PERMISSIONS.SECURITY_AUDIT_READ}>
                  <SecurityAuditPage />
                </ProtectedRoute>
              }
            />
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
    </ProtectedRoute>
  )
}

function App() {
  return (
    <BrowserRouter>
      <WorkspaceProvider>
        <AuthProvider>
          <Suspense fallback={<RouteFallback />}>
            <Routes>
              <Route path="/login" element={<LoginPage />} />
              <Route
                path="/change-password"
                element={
                  <ProtectedRoute allowWhenPasswordChangeRequired>
                    <AppShell>
                      <ChangePasswordPage />
                    </AppShell>
                  </ProtectedRoute>
                }
              />
              <Route path="/*" element={<AuthenticatedLayoutRoutes />} />
            </Routes>
          </Suspense>
        </AuthProvider>
      </WorkspaceProvider>
    </BrowserRouter>
  )
}

export default App
