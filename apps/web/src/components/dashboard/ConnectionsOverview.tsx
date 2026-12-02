import { Link } from 'react-router-dom'
import { ArrowUpRight } from 'lucide-react'
import type { Connection, ConnectionStatus } from '../../types/connection'
import { formatPipelineTimestamp } from '../pipelines/pipelineHelpers'
import { Badge } from '../ui/Badge'
import type { BadgeTone } from '../ui/Badge'
import {
  Card,
  CardDescription,
  CardHeader,
  CardTitle,
} from '../ui/Card'
import { ConnectorIcon } from '../ui/ConnectorIcon'

interface ConnectionsOverviewProps {
  connections: Connection[]
  isLoading?: boolean
}

function getStatusTone(status: ConnectionStatus): BadgeTone {
  switch (status) {
    case 'Connected':
      return 'emerald'
    case 'Error':
      return 'rose'
    default:
      return 'zinc'
  }
}

export function ConnectionsOverview({
  connections,
  isLoading = false,
}: ConnectionsOverviewProps) {
  return (
    <Card className="flex h-full flex-col dark:border-zinc-800 dark:bg-zinc-900">
      <CardHeader>
        <div>
          <CardTitle>Connections</CardTitle>
          <CardDescription>Saved source and destination endpoints</CardDescription>
        </div>
        <Link
          to="/connections"
          className="inline-flex items-center gap-1 rounded text-xs font-medium text-emerald-700 transition-colors hover:text-emerald-800 focus-visible:ring-2 focus-visible:ring-emerald-600 focus-visible:outline-none dark:text-emerald-400"
        >
          <span>Manage</span>
          <ArrowUpRight className="h-3.5 w-3.5" aria-hidden="true" />
        </Link>
      </CardHeader>

      {isLoading && connections.length === 0 ? (
        <div className="px-5 py-8 text-center text-xs text-zinc-500">
          Loading saved connections…
        </div>
      ) : connections.length === 0 ? (
        <div className="flex flex-1 flex-col items-center justify-center gap-2 px-5 py-8 text-center">
          <p className="text-xs text-zinc-500 dark:text-zinc-400">
            No persistent connections created yet.
          </p>
          <Link
            to="/connections"
            className="text-xs font-medium text-emerald-700 hover:underline dark:text-emerald-400"
          >
            Add your first connection
          </Link>
        </div>
      ) : (
        <div className="divide-y divide-zinc-100 dark:divide-zinc-800">
          {connections.slice(0, 5).map((conn) => (
            <div
              key={conn.id}
              className="flex items-center justify-between gap-3 px-5 py-3 transition-colors hover:bg-zinc-50/70 dark:hover:bg-zinc-950/60"
            >
              <div className="flex min-w-0 items-center gap-3">
                <ConnectorIcon type={conn.type} />
                <div className="min-w-0">
                  <div className="truncate text-xs font-semibold text-zinc-900 dark:text-zinc-100">
                    {conn.name}
                  </div>
                  <div className="mt-0.5 flex items-center gap-1.5 text-[11px] text-zinc-500 dark:text-zinc-400">
                    <span>{conn.type}</span>
                    {conn.endpoint && (
                      <>
                        <span aria-hidden="true">·</span>
                        <span className="truncate font-mono text-[10px] text-zinc-400">
                          {conn.endpoint}
                        </span>
                      </>
                    )}
                  </div>
                </div>
              </div>

              <div className="flex shrink-0 flex-col items-end gap-1">
                <Badge tone={getStatusTone(conn.status)} dot>
                  {conn.status}
                </Badge>
                <span className="text-[11px] text-zinc-400 tabular-nums">
                  {conn.lastTestedAt
                    ? `Tested ${formatPipelineTimestamp(conn.lastTestedAt)}`
                    : 'Not tested yet'}
                </span>
              </div>
            </div>
          ))}
        </div>
      )}
    </Card>
  )
}
