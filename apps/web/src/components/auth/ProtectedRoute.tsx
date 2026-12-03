import type { ReactNode } from 'react'
import { Loader2 } from 'lucide-react'
import { Navigate, useLocation } from 'react-router-dom'
import { AccessDeniedPage } from '../../pages/AccessDeniedPage.tsx'
import type { Permission } from '../../types/auth.ts'
import { useAuth } from './AuthContext.tsx'

interface ProtectedRouteProps {
  children: ReactNode
  requiredPermission?: Permission
  allowWhenPasswordChangeRequired?: boolean
}

export function ProtectedRoute({
  children,
  requiredPermission,
  allowWhenPasswordChangeRequired = false,
}: ProtectedRouteProps) {
  const { isLoading, authenticated, user, hasPermission } = useAuth()
  const location = useLocation()

  if (isLoading) {
    return (
      <div
        role="status"
        aria-live="polite"
        className="flex min-h-screen items-center justify-center bg-[var(--db-bg)] text-sm text-zinc-600 dark:text-zinc-300"
      >
        <div className="flex items-center gap-2.5 rounded-lg border border-zinc-200 bg-white px-4 py-3 shadow-xs dark:border-zinc-800 dark:bg-zinc-900">
          <Loader2 className="h-4 w-4 animate-spin text-emerald-600" aria-hidden="true" />
          <span>Verifying DataBridge session…</span>
        </div>
      </div>
    )
  }

  if (!authenticated || user === null) {
    const target = `${location.pathname}${location.search}`
    const loginPath =
      target && target !== '/' && !target.startsWith('/login')
        ? `/login?next=${encodeURIComponent(target)}`
        : '/login'
    return <Navigate to={loginPath} replace />
  }

  if (user.mustChangePassword && !allowWhenPasswordChangeRequired) {
    return <Navigate to="/change-password" replace />
  }

  if (requiredPermission && !hasPermission(requiredPermission)) {
    return <AccessDeniedPage requiredPermission={requiredPermission} />
  }

  return <>{children}</>
}
