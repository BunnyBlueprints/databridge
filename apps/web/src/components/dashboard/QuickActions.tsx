import { Link } from 'react-router-dom'
import {
  Activity,
  ArrowRight,
  Cable,
  CalendarClock,
  Layers,
} from 'lucide-react'
import {
  Card,
  CardContent,
  CardDescription,
  CardHeader,
  CardTitle,
} from '../ui/Card'
import { useAuth } from '../auth/AuthContext.tsx'
import { PERMISSIONS, type Permission } from '../../types/auth.ts'

const QUICK_ACTIONS: ReadonlyArray<{
  title: string
  description: string
  to: string
  icon: typeof Layers
  requiredPermission?: Permission
}> = [
  {
    title: 'Create Pipeline',
    description: 'Configure full or incremental sync execution',
    to: '/pipelines/new',
    icon: Layers,
    requiredPermission: PERMISSIONS.PIPELINES_WRITE,
  },
  {
    title: 'Add Connection',
    description: 'Register and test PostgreSQL, MongoDB, or other connectors',
    to: '/connections',
    icon: Cable,
    requiredPermission: PERMISSIONS.CONNECTIONS_MANAGE,
  },
  {
    title: 'Manage Schedules',
    description: 'Inspect worker health and recurring triggers',
    to: '/schedules',
    icon: CalendarClock,
  },
  {
    title: 'Run Monitor',
    description: 'Inspect run logs, checkpoints, and retention',
    to: '/runs',
    icon: Activity,
  },
]

export function QuickActions() {
  const { hasPermission } = useAuth()
  const visibleActions = QUICK_ACTIONS.filter(
    (action) =>
      !action.requiredPermission || hasPermission(action.requiredPermission),
  )

  return (
    <Card className="dark:border-zinc-800 dark:bg-zinc-900">
      <CardHeader>
        <div>
          <CardTitle>Quick Actions</CardTitle>
          <CardDescription>Common engineering workflows</CardDescription>
        </div>
      </CardHeader>

      <CardContent className="grid grid-cols-1 gap-2.5 p-4 sm:grid-cols-2 lg:grid-cols-4">
        {visibleActions.map((action) => {
          const Icon = action.icon
          return (
            <Link
              key={action.to}
              to={action.to}
              className="group flex items-center justify-between gap-3 rounded-md border border-zinc-200/80 bg-zinc-50/50 p-3 transition-colors hover:border-emerald-300/80 hover:bg-emerald-50/40 focus-visible:ring-2 focus-visible:ring-emerald-600 focus-visible:outline-none dark:border-zinc-800 dark:bg-zinc-950/60 dark:hover:border-emerald-800 dark:hover:bg-emerald-950/20"
            >
              <div className="flex min-w-0 items-center gap-3">
                <span className="flex h-8 w-8 shrink-0 items-center justify-center rounded-md border border-zinc-200/80 bg-white text-zinc-600 transition-colors group-hover:border-emerald-200 group-hover:text-emerald-700 dark:border-zinc-800 dark:bg-zinc-900 dark:text-zinc-300">
                  <Icon className="h-4 w-4" aria-hidden="true" />
                </span>
                <div className="min-w-0">
                  <div className="truncate text-xs font-semibold text-zinc-900 dark:text-zinc-100">
                    {action.title}
                  </div>
                  <div className="truncate text-[11px] text-zinc-500 dark:text-zinc-400">
                    {action.description}
                  </div>
                </div>
              </div>
              <ArrowRight
                className="h-3.5 w-3.5 shrink-0 text-zinc-400 transition-transform group-hover:translate-x-0.5 group-hover:text-emerald-700"
                aria-hidden="true"
              />
            </Link>
          )
        })}
      </CardContent>
    </Card>
  )
}
