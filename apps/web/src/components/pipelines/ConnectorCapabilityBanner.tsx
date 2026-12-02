import { AlertTriangle, Check, Info, X } from 'lucide-react'
import type { ConnectorCapability } from '../../types/pipeline.ts'
import { Badge } from '../ui/Badge.tsx'

interface ConnectorCapabilityBannerProps {
  role: 'source' | 'destination'
  capability: ConnectorCapability | undefined
}

export function ConnectorCapabilityBanner({
  role,
  capability,
}: ConnectorCapabilityBannerProps) {
  if (!capability) return null

  const roleSupported =
    role === 'source' ? capability.canExtractData : capability.canWriteData

  return (
    <div className="rounded-md border border-zinc-200/80 bg-zinc-50/70 p-3 text-xs dark:border-zinc-800 dark:bg-zinc-950/60">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex items-center gap-2">
          <Info className="h-3.5 w-3.5 text-zinc-500" aria-hidden="true" />
          <span className="font-semibold text-zinc-900 dark:text-zinc-100">
            {capability.connectorType} {role === 'source' ? 'Source' : 'Destination'} Capabilities
          </span>
        </div>
        <Badge tone={roleSupported ? 'emerald' : 'rose'}>
          {roleSupported
            ? role === 'source'
              ? 'Read supported'
              : 'Write supported'
            : role === 'source'
              ? 'Extraction unsupported'
              : 'Write unsupported'}
        </Badge>
      </div>

      <div className="mt-2.5 grid grid-cols-2 gap-1.5 sm:grid-cols-4">
        <CapabilityChip
          label="Schema Discovery"
          enabled={capability.canDiscoverSchemas}
        />
        {role === 'source' ? (
          <>
            <CapabilityChip
              label="Extract Data"
              enabled={capability.canExtractData}
            />
            <CapabilityChip
              label="Timestamp Cursor"
              enabled={capability.supportsIncrementalTimestamp}
            />
            <CapabilityChip
              label="Monotonic Cursor"
              enabled={capability.supportsIncrementalMonotonicId}
            />
          </>
        ) : (
          <>
            <CapabilityChip label="Insert-Only" enabled={capability.supportsInsertOnly} />
            <CapabilityChip label="Upsert" enabled={capability.supportsUpsert} />
            <CapabilityChip
              label="Batch Tx"
              enabled={capability.supportsTransactionalWrites}
            />
          </>
        )}
      </div>

      {capability.restrictions.length > 0 && (
        <ul className="mt-2.5 space-y-1 border-t border-zinc-200/70 pt-2 text-[11px] text-zinc-600 dark:border-zinc-800 dark:text-zinc-400">
          {capability.restrictions.map((note) => (
            <li key={note} className="flex items-start gap-1.5">
              <AlertTriangle
                className="mt-0.5 h-3 w-3 shrink-0 text-amber-500"
                aria-hidden="true"
              />
              <span>{note}</span>
            </li>
          ))}
        </ul>
      )}
    </div>
  )
}

function CapabilityChip({ label, enabled }: { label: string; enabled: boolean }) {
  return (
    <span
      className={`inline-flex items-center gap-1 rounded border px-1.5 py-0.5 text-[11px] font-medium ${
        enabled
          ? 'border-emerald-200/80 bg-emerald-50/70 text-emerald-700 dark:border-emerald-900/60 dark:bg-emerald-950/30 dark:text-emerald-300'
          : 'border-zinc-200 bg-white text-zinc-400 dark:border-zinc-800 dark:bg-zinc-900 dark:text-zinc-500'
      }`}
    >
      {enabled ? (
        <Check className="h-3 w-3 shrink-0" aria-hidden="true" />
      ) : (
        <X className="h-3 w-3 shrink-0" aria-hidden="true" />
      )}
      <span className="truncate">{label}</span>
    </span>
  )
}
