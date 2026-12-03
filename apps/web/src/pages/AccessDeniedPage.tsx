import { Link } from 'react-router-dom'
import { ArrowLeft, ShieldAlert } from 'lucide-react'
import { useAuth } from '../components/auth/AuthContext.tsx'
import { getRoleDisplayLabel } from '../components/auth/authRouting.ts'
import { Badge } from '../components/ui/Badge.tsx'
import { Card, CardContent } from '../components/ui/Card.tsx'

export function AccessDeniedPage({
  requiredPermission,
}: {
  requiredPermission?: string
}) {
  const { user } = useAuth()

  return (
    <div className="mx-auto max-w-xl py-12">
      <Card className="dark:border-zinc-800 dark:bg-zinc-900">
        <CardContent className="space-y-4 p-6">
          <div className="flex items-start gap-3">
            <div className="flex h-10 w-10 shrink-0 items-center justify-center rounded-lg bg-rose-50 text-rose-600 dark:bg-rose-950/50 dark:text-rose-400">
              <ShieldAlert className="h-5 w-5" aria-hidden="true" />
            </div>
            <div className="space-y-1">
              <h1 className="text-lg font-semibold text-zinc-950 dark:text-zinc-100">
                Access Denied
              </h1>
              <p className="text-sm text-zinc-600 dark:text-zinc-400">
                Your current account role does not permit access to this section
                or operation.
              </p>
            </div>
          </div>

          <div className="flex flex-wrap items-center gap-2 rounded-md border border-zinc-200 bg-zinc-50 px-3 py-2 text-xs text-zinc-700 dark:border-zinc-800 dark:bg-zinc-950 dark:text-zinc-300">
            <span>Signed in as:</span>
            <span className="font-medium text-zinc-900 dark:text-zinc-100">
              {user?.email ?? 'Unknown'}
            </span>
            {user && (
              <Badge tone="zinc">{getRoleDisplayLabel(user.role)}</Badge>
            )}
            {requiredPermission && (
              <span className="ml-auto font-mono text-[11px] text-zinc-500">
                {requiredPermission}
              </span>
            )}
          </div>

          <div className="pt-1">
            <Link
              to="/"
              className="inline-flex h-8 items-center gap-1.5 rounded-md border border-zinc-200 bg-white px-3 text-xs font-medium text-zinc-800 hover:bg-zinc-50 focus-visible:ring-2 focus-visible:ring-emerald-600 focus-visible:outline-none dark:border-zinc-700 dark:bg-zinc-950 dark:text-zinc-200 dark:hover:bg-zinc-800"
            >
              <ArrowLeft className="h-3.5 w-3.5" aria-hidden="true" />
              <span>Return to Dashboard</span>
            </Link>
          </div>
        </CardContent>
      </Card>
    </div>
  )
}
