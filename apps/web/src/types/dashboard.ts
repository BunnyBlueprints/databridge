export type DateRangeKey = '24h' | '7d' | '30d'

export interface DateRangeOption {
  key: DateRangeKey
  label: string
  shortLabel: string
  windowHours: number
}

export const DATE_RANGE_OPTIONS: DateRangeOption[] = [
  { key: '24h', label: 'Last 24 hours', shortLabel: '24h', windowHours: 24 },
  { key: '7d', label: 'Last 7 days', shortLabel: '7d', windowHours: 168 },
  { key: '30d', label: 'Last 30 days', shortLabel: '30d', windowHours: 720 },
]

export type ConnectorType =
  | 'PostgreSQL'
  | 'MySQL'
  | 'MongoDB'
  | 'REST API'
  | 'CSV'
  | 'JSON'

export interface KpiMetricData {
  id: 'connections' | 'pipelines' | 'active_runs' | 'volume'
  label: string
  value: string
  secondaryText: string
  indicator?: {
    label: string
    tone: 'emerald' | 'amber' | 'rose' | 'neutral'
  }
  sparkline: number[]
}

export interface SyncActivityPoint {
  label: string
  fullLabel: string
  successfulSyncs: number
  failedSyncs: number
  recordsProcessed: number
}
