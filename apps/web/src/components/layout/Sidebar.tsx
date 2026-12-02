import { NavLink } from 'react-router-dom'
import {
  Activity,
  Cable,
  CalendarClock,
  Compass,
  Layers,
  LayoutDashboard,
  Moon,
  PanelLeftClose,
  PanelLeftOpen,
  PlaySquare,
  Settings,
  Sun,
  Workflow,
  X,
} from 'lucide-react'
import type { LucideIcon } from 'lucide-react'
import { Tooltip } from '../ui/Tooltip'
import { useWorkspace } from './WorkspaceContext'

interface NavItemConfig {
  label: string
  to: string
  icon: LucideIcon
  end?: boolean
}

interface NavGroupConfig {
  title: string
  items: NavItemConfig[]
}

const NAV_GROUPS: NavGroupConfig[] = [
  {
    title: 'Overview',
    items: [
      { label: 'Dashboard', to: '/', icon: LayoutDashboard, end: true },
    ],
  },
  {
    title: 'Data Management',
    items: [
      { label: 'Connections', to: '/connections', icon: Cable },
      { label: 'Data Explorer', to: '/data-explorer', icon: Compass },
      { label: 'Mapping Studio', to: '/mapping-studio', icon: Workflow },
      { label: 'Pipelines', to: '/pipelines', icon: Layers },
      { label: 'Schedules', to: '/schedules', icon: CalendarClock },
    ],
  },
  {
    title: 'Observability',
    items: [
      { label: 'Run Monitor', to: '/runs', icon: PlaySquare },
      { label: 'Activity Logs', to: '/activity-logs', icon: Activity },
    ],
  },
  {
    title: 'System',
    items: [{ label: 'Settings', to: '/settings', icon: Settings }],
  },
]

interface SidebarProps {
  collapsed: boolean
  onToggleCollapse?: () => void
  onNavigate?: () => void
  mobileCloseButton?: boolean
}

function DataBridgeLogo() {
  return (
    <div className="flex h-7 w-7 shrink-0 items-center justify-center rounded-md bg-emerald-600 text-white shadow-[inset_0_1px_0_rgba(255,255,255,0.2)]">
      <svg
        width="16"
        height="16"
        viewBox="0 0 16 16"
        fill="none"
        aria-hidden="true"
      >
        <path
          d="M2.5 5.5C4.5 5.5 5.5 10.5 8 10.5C10.5 10.5 11.5 5.5 13.5 5.5"
          stroke="currentColor"
          strokeWidth="1.6"
          strokeLinecap="round"
        />
        <circle cx="2.5" cy="5.5" r="1.5" fill="currentColor" />
        <circle cx="13.5" cy="5.5" r="1.5" fill="currentColor" />
        <circle cx="8" cy="10.5" r="1.5" fill="currentColor" />
      </svg>
    </div>
  )
}

export function Sidebar({
  collapsed,
  onToggleCollapse,
  onNavigate,
  mobileCloseButton = false,
}: SidebarProps) {
  const { theme, toggleTheme, instanceLabel } = useWorkspace()

  return (
    <div className="flex h-full flex-col bg-white select-none dark:bg-zinc-950">
      {/* Brand header */}
      <div
        className={`flex h-14 shrink-0 items-center border-b border-zinc-200/80 px-3 dark:border-zinc-800 ${
          collapsed ? 'justify-center' : 'justify-between'
        }`}
      >
        <NavLink
          to="/"
          onClick={onNavigate}
          className="flex min-w-0 items-center gap-2.5 rounded-md focus-visible:ring-2 focus-visible:ring-emerald-600 focus-visible:outline-none"
        >
          <DataBridgeLogo />
          {!collapsed && (
            <span className="truncate text-sm font-semibold tracking-tight text-zinc-900 dark:text-zinc-100">
              DataBridge
            </span>
          )}
        </NavLink>

        {mobileCloseButton ? (
          <button
            type="button"
            onClick={onNavigate}
            aria-label="Close navigation menu"
            className="inline-flex h-7 w-7 cursor-pointer items-center justify-center rounded-md text-zinc-500 hover:bg-zinc-100 hover:text-zinc-900 focus-visible:ring-2 focus-visible:ring-emerald-600 focus-visible:outline-none dark:hover:bg-zinc-800 dark:hover:text-zinc-100"
          >
            <X className="h-4 w-4" aria-hidden="true" />
          </button>
        ) : (
          onToggleCollapse &&
          !collapsed && (
            <button
              type="button"
              onClick={onToggleCollapse}
              aria-label="Collapse sidebar"
              title="Collapse sidebar"
              className="inline-flex h-7 w-7 cursor-pointer items-center justify-center rounded-md text-zinc-400 transition-colors hover:bg-zinc-100 hover:text-zinc-700 focus-visible:ring-2 focus-visible:ring-emerald-600 focus-visible:outline-none dark:hover:bg-zinc-800 dark:hover:text-zinc-200"
            >
              <PanelLeftClose className="h-4 w-4" aria-hidden="true" />
            </button>
          )
        )}
      </div>

      {/* Expand button when collapsed */}
      {collapsed && onToggleCollapse && (
        <div className="flex justify-center border-b border-zinc-100 py-2 dark:border-zinc-800">
          <Tooltip label="Expand sidebar">
            <div className="flex w-full justify-center">
              <button
                type="button"
                onClick={onToggleCollapse}
                aria-label="Expand sidebar"
                className="inline-flex h-8 w-8 cursor-pointer items-center justify-center rounded-md text-zinc-500 transition-colors hover:bg-zinc-100 hover:text-zinc-900 focus-visible:ring-2 focus-visible:ring-emerald-600 focus-visible:outline-none dark:hover:bg-zinc-800 dark:hover:text-zinc-100"
              >
                <PanelLeftOpen className="h-4 w-4" aria-hidden="true" />
              </button>
            </div>
          </Tooltip>
        </div>
      )}

      {/* Control plane context indicator */}
      {!collapsed && (
        <div className="border-b border-zinc-200/80 px-3 py-2.5 dark:border-zinc-800">
          <div className="flex items-center gap-2 rounded-md border border-zinc-200/90 bg-zinc-50/70 px-2.5 py-1.5 dark:border-zinc-800 dark:bg-zinc-900">
            <span
              className="h-2 w-2 shrink-0 rounded-full bg-emerald-500"
              aria-hidden="true"
            />
            <div className="min-w-0">
              <div className="truncate text-xs font-medium text-zinc-900 dark:text-zinc-100">
                {instanceLabel}
              </div>
              <div className="truncate text-[11px] text-zinc-500 dark:text-zinc-400">
                Single-Operator Mode
              </div>
            </div>
          </div>
        </div>
      )}

      {/* Navigation groups */}
      <nav
        aria-label="Primary navigation"
        className="flex-1 space-y-4 overflow-y-auto px-2.5 py-3"
      >
        {NAV_GROUPS.map((group, groupIdx) => (
          <div
            key={group.title}
            className={
              groupIdx > 0
                ? 'border-t border-zinc-100 pt-3 dark:border-zinc-800/80'
                : undefined
            }
          >
            {!collapsed && (
              <div className="mb-1.5 px-2 text-[11px] font-medium tracking-wider text-zinc-400 uppercase dark:text-zinc-500">
                {group.title}
              </div>
            )}
            <ul className="space-y-0.5">
              {group.items.map((item) => {
                const Icon = item.icon
                return (
                  <li key={item.to}>
                    <Tooltip label={item.label} enabled={collapsed}>
                      <NavLink
                        to={item.to}
                        end={item.end}
                        onClick={onNavigate}
                        className={({ isActive }) =>
                          `flex w-full items-center rounded-md text-[13px] font-medium transition-colors focus-visible:ring-2 focus-visible:ring-emerald-600 focus-visible:outline-none ${
                            collapsed
                              ? 'justify-center p-2'
                              : 'gap-2.5 px-2.5 py-1.5'
                          } ${
                            isActive
                              ? 'bg-emerald-50 text-emerald-700 dark:bg-emerald-950/60 dark:text-emerald-300'
                              : 'text-zinc-600 hover:bg-zinc-100/80 hover:text-zinc-900 dark:text-zinc-400 dark:hover:bg-zinc-900 dark:hover:text-zinc-100'
                          }`
                        }
                      >
                        {({ isActive }) => (
                          <>
                            <Icon
                              className={`h-4 w-4 shrink-0 ${
                                isActive
                                  ? 'text-emerald-600 dark:text-emerald-400'
                                  : 'text-zinc-400 dark:text-zinc-500'
                              }`}
                              aria-hidden="true"
                            />
                            {!collapsed && (
                              <span className="truncate">{item.label}</span>
                            )}
                          </>
                        )}
                      </NavLink>
                    </Tooltip>
                  </li>
                )
              })}
            </ul>
          </div>
        ))}
      </nav>

      {/* Bottom theme toggle */}
      <div className="border-t border-zinc-200/80 p-2.5 dark:border-zinc-800">
        <Tooltip
          label={theme === 'dark' ? 'Switch to light theme' : 'Switch to dark theme'}
          enabled={collapsed}
        >
          <button
            type="button"
            onClick={toggleTheme}
            aria-label={theme === 'dark' ? 'Switch to light theme' : 'Switch to dark theme'}
            className={`flex w-full cursor-pointer items-center rounded-md px-2 py-1.5 text-xs font-medium text-zinc-700 transition-colors hover:bg-zinc-100 focus-visible:ring-2 focus-visible:ring-emerald-600 focus-visible:outline-none dark:text-zinc-300 dark:hover:bg-zinc-900 ${
              collapsed ? 'justify-center' : 'justify-between gap-2'
            }`}
          >
            <span className="flex items-center gap-2">
              {theme === 'dark' ? (
                <Sun className="h-4 w-4 text-amber-400" aria-hidden="true" />
              ) : (
                <Moon className="h-4 w-4 text-zinc-500" aria-hidden="true" />
              )}
              {!collapsed && (
                <span>{theme === 'dark' ? 'Light Theme' : 'Dark Theme'}</span>
              )}
            </span>
          </button>
        </Tooltip>
      </div>
    </div>
  )
}
