import { useEffect, useMemo, useRef, useState } from 'react'
import { DATE_RANGE_OPTIONS, type DateRangeKey, type SyncActivityPoint } from '../../types/dashboard'
import {
  Card,
  CardContent,
  CardDescription,
  CardHeader,
  CardTitle,
} from '../ui/Card'

interface SyncActivityChartProps {
  points: SyncActivityPoint[]
  range: DateRangeKey
  onRangeChange: (range: DateRangeKey) => void
  isLoading?: boolean
}

function formatCompactCount(num: number): string {
  if (num >= 1_000_000) return `${(num / 1_000_000).toFixed(1)}M`
  if (num >= 1_000) return `${(num / 1_000).toFixed(1)}K`
  return num.toString()
}

export function SyncActivityChart({
  points,
  range,
  onRangeChange,
  isLoading = false,
}: SyncActivityChartProps) {
  const containerRef = useRef<HTMLDivElement>(null)
  const [containerWidth, setContainerWidth] = useState(640)
  const [hoveredIdx, setHoveredIdx] = useState<number | null>(null)
  const [showRecordsLine, setShowRecordsLine] = useState(true)

  useEffect(() => {
    const el = containerRef.current
    if (!el) return
    const updateWidth = () => {
      const next = Math.max(300, Math.floor(el.clientWidth))
      setContainerWidth(next)
    }
    updateWidth()
    const observer = new ResizeObserver(updateWidth)
    observer.observe(el)
    return () => observer.disconnect()
  }, [])

  const totals = useMemo(
    () =>
      points.reduce(
        (acc, point) => ({
          successful: acc.successful + point.successfulSyncs,
          failed: acc.failed + point.failedSyncs,
          records: acc.records + point.recordsProcessed,
        }),
        { successful: 0, failed: 0, records: 0 },
      ),
    [points],
  )

  const chartHeight = 224
  const padding = {
    top: 16,
    right: showRecordsLine ? 52 : 16,
    bottom: 28,
    left: 44,
  }
  const innerWidth = Math.max(120, containerWidth - padding.left - padding.right)
  const innerHeight = chartHeight - padding.top - padding.bottom

  const maxSyncs = useMemo(() => {
    const peak = Math.max(4, ...points.map((d) => d.successfulSyncs + d.failedSyncs))
    return Math.ceil(peak * 1.2)
  }, [points])

  const maxRecords = useMemo(() => {
    const peak = Math.max(10, ...points.map((d) => d.recordsProcessed))
    return Math.ceil(peak * 1.2)
  }, [points])

  const yTicks = [0, 0.25, 0.5, 0.75, 1]
  const bucketWidth = points.length > 0 ? innerWidth / points.length : innerWidth
  const barWidth = Math.min(28, Math.max(8, bucketWidth * 0.42))

  const recordsLinePath = useMemo(() => {
    if (!showRecordsLine || points.length === 0) return ''
    return points
      .map((pt, idx) => {
        const x = padding.left + bucketWidth * idx + bucketWidth / 2
        const y =
          padding.top +
          innerHeight -
          (pt.recordsProcessed / maxRecords) * innerHeight
        return `${idx === 0 ? 'M' : 'L'} ${x.toFixed(1)} ${y.toFixed(1)}`
      })
      .join(' ')
  }, [showRecordsLine, points, padding.left, padding.top, bucketWidth, innerHeight, maxRecords])

  const hoveredPoint = hoveredIdx !== null ? points[hoveredIdx] : null

  return (
    <Card className="flex h-full flex-col dark:border-zinc-800 dark:bg-zinc-900">
      <CardHeader>
        <div>
          <CardTitle>Sync Activity</CardTitle>
          <CardDescription>
            Observed executions and committed rows across time buckets
          </CardDescription>
        </div>

        <div className="flex flex-wrap items-center gap-3">
          <div className="hidden items-center gap-4 text-xs text-zinc-500 sm:flex dark:text-zinc-400">
            <span>
              <strong className="font-semibold text-zinc-900 tabular-nums dark:text-zinc-100">
                {totals.successful.toLocaleString()}
              </strong>{' '}
              succeeded
            </span>
            <span>
              <strong className="font-semibold text-rose-700 tabular-nums dark:text-rose-400">
                {totals.failed.toLocaleString()}
              </strong>{' '}
              failed
            </span>
            <span>
              <strong className="font-semibold text-zinc-900 tabular-nums dark:text-zinc-100">
                {formatCompactCount(totals.records)}
              </strong>{' '}
              rows
            </span>
          </div>

          <div
            className="inline-flex rounded-md border border-zinc-200 bg-zinc-50 p-0.5 dark:border-zinc-800 dark:bg-zinc-950"
            role="group"
            aria-label="Sync activity time range"
          >
            {DATE_RANGE_OPTIONS.map((opt) => {
              const active = opt.key === range
              return (
                <button
                  key={opt.key}
                  type="button"
                  onClick={() => {
                    setHoveredIdx(null)
                    onRangeChange(opt.key)
                  }}
                  aria-pressed={active}
                  className={`cursor-pointer rounded px-2 py-1 text-xs font-medium transition-colors focus-visible:ring-2 focus-visible:ring-emerald-600 focus-visible:outline-none ${
                    active
                      ? 'bg-white text-zinc-900 shadow-[0_1px_2px_rgba(15,23,42,0.06)] dark:bg-zinc-800 dark:text-zinc-100'
                      : 'text-zinc-500 hover:text-zinc-900 dark:text-zinc-400 dark:hover:text-zinc-100'
                  }`}
                >
                  {opt.shortLabel}
                </button>
              )
            })}
          </div>
        </div>
      </CardHeader>

      <CardContent className="flex flex-1 flex-col justify-between pt-4">
        <div className="mb-3 flex flex-wrap items-center justify-between gap-2 text-xs">
          <div className="flex flex-wrap items-center gap-4">
            <span className="inline-flex items-center gap-1.5 text-zinc-600 dark:text-zinc-300">
              <span
                className="h-2.5 w-2.5 rounded-[2px] bg-emerald-600"
                aria-hidden="true"
              />
              Completed
            </span>
            <span className="inline-flex items-center gap-1.5 text-zinc-600 dark:text-zinc-300">
              <span
                className="h-2.5 w-2.5 rounded-[2px] bg-rose-500"
                aria-hidden="true"
              />
              Failed
            </span>
          </div>

          <button
            type="button"
            onClick={() => setShowRecordsLine((prev) => !prev)}
            aria-pressed={showRecordsLine}
            className={`inline-flex cursor-pointer items-center gap-1.5 rounded border px-2 py-0.5 text-xs transition-colors focus-visible:ring-2 focus-visible:ring-emerald-600 focus-visible:outline-none ${
              showRecordsLine
                ? 'border-zinc-200 bg-zinc-50 text-zinc-700 dark:border-zinc-700 dark:bg-zinc-800 dark:text-zinc-200'
                : 'border-transparent text-zinc-400 hover:text-zinc-600'
            }`}
          >
            <span
              className="h-0.5 w-3 border-t-2 border-dashed border-slate-500"
              aria-hidden="true"
            />
            Rows processed
          </button>
        </div>

        {points.length === 0 ? (
          <div className="flex h-[224px] items-center justify-center rounded border border-dashed border-zinc-200 text-xs text-zinc-500 dark:border-zinc-800 dark:text-zinc-400">
            {isLoading
              ? 'Loading trend telemetry…'
              : 'No execution buckets recorded in this window yet.'}
          </div>
        ) : (
          <div
            ref={containerRef}
            className="relative w-full select-none"
            onMouseLeave={() => setHoveredIdx(null)}
          >
            <svg
              width={containerWidth}
              height={chartHeight}
              viewBox={`0 0 ${containerWidth} ${chartHeight}`}
              className="block w-full overflow-visible"
              role="img"
              aria-label={`Sync activity chart for ${range}`}
            >
              {yTicks.map((ratio) => {
                const y = padding.top + innerHeight - ratio * innerHeight
                const syncVal = Math.round(ratio * maxSyncs)
                const recVal = Math.round(ratio * maxRecords)
                return (
                  <g key={ratio}>
                    <line
                      x1={padding.left}
                      y1={y}
                      x2={padding.left + innerWidth}
                      y2={y}
                      stroke={ratio === 0 ? '#71717a' : '#e4e4e7'}
                      strokeDasharray={ratio === 0 ? undefined : '3 3'}
                      strokeOpacity={ratio === 0 ? 0.5 : 0.45}
                      strokeWidth="1"
                    />
                    <text
                      x={padding.left - 8}
                      y={y + 3.5}
                      textAnchor="end"
                      className="fill-zinc-400 text-[10px] tabular-nums"
                    >
                      {syncVal}
                    </text>
                    {showRecordsLine && (
                      <text
                        x={padding.left + innerWidth + 8}
                        y={y + 3.5}
                        textAnchor="start"
                        className="fill-slate-400 text-[10px] tabular-nums"
                      >
                        {formatCompactCount(recVal)}
                      </text>
                    )}
                  </g>
                )
              })}

              {points.map((pt, idx) => {
                const centerX = padding.left + bucketWidth * idx + bucketWidth / 2
                const x = centerX - barWidth / 2
                const succH = (pt.successfulSyncs / maxSyncs) * innerHeight
                const failH = (pt.failedSyncs / maxSyncs) * innerHeight
                const succY = padding.top + innerHeight - succH
                const failY = succY - failH
                return (
                  <g
                    key={pt.fullLabel + idx}
                    onMouseEnter={() => setHoveredIdx(idx)}
                  >
                    <rect
                      x={padding.left + bucketWidth * idx}
                      y={padding.top}
                      width={bucketWidth}
                      height={innerHeight}
                      fill="transparent"
                    />
                    {succH > 0 && (
                      <rect
                        x={x}
                        y={succY}
                        width={barWidth}
                        height={succH}
                        rx="2"
                        fill="#059669"
                      />
                    )}
                    {failH > 0 && (
                      <rect
                        x={x}
                        y={failY}
                        width={barWidth}
                        height={failH}
                        rx="2"
                        fill="#f43f5e"
                      />
                    )}
                    <text
                      x={centerX}
                      y={chartHeight - 8}
                      textAnchor="middle"
                      className="fill-zinc-400 text-[10px] tabular-nums"
                    >
                      {pt.label}
                    </text>
                  </g>
                )
              })}

              {showRecordsLine && recordsLinePath && (
                <path
                  d={recordsLinePath}
                  fill="none"
                  stroke="#64748b"
                  strokeWidth="1.75"
                  strokeDasharray="4 3"
                />
              )}
            </svg>

            {hoveredPoint && (
              <div className="pointer-events-none mt-2 flex items-center justify-between rounded border border-zinc-200 bg-zinc-50 px-3 py-1.5 text-[11px] text-zinc-700 dark:border-zinc-800 dark:bg-zinc-950 dark:text-zinc-300">
                <span className="font-medium">{hoveredPoint.fullLabel}</span>
                <span className="tabular-nums">
                  {hoveredPoint.successfulSyncs} succeeded · {hoveredPoint.failedSyncs}{' '}
                  failed · {hoveredPoint.recordsProcessed.toLocaleString()} rows
                </span>
              </div>
            )}
          </div>
        )}
      </CardContent>
    </Card>
  )
}
