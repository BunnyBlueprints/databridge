import { useCallback, useEffect, useRef, useState, type FormEvent } from 'react'
import {
  AlertCircle,
  CheckCircle2,
  ChevronLeft,
  ChevronRight,
  KeyRound,
  Loader2,
  Pencil,
  Plus,
  RefreshCw,
  Search,
  ShieldOff,
  UserCheck,
  UserX,
  Users,
  X,
} from 'lucide-react'
import { useAuth } from '../components/auth/AuthContext.tsx'
import {
  getRoleBadgeTone,
  getRoleDisplayLabel,
} from '../components/auth/authRouting.ts'
import { formatPipelineTimestamp } from '../components/pipelines/pipelineHelpers.ts'
import { Badge } from '../components/ui/Badge.tsx'
import { Button } from '../components/ui/Button.tsx'
import { Card, CardContent } from '../components/ui/Card.tsx'
import {
  AuthApiClientError,
  createUser,
  disableUser,
  enableUser,
  listUsers,
  resetUserPassword,
  revokeUserSessions,
  updateUser,
} from '../services/authService.ts'
import type { UserRecord, UserRole, UserStatus } from '../types/auth.ts'

const PAGE_LIMIT = 25

type ConfirmAction =
  | { type: 'disable'; user: UserRecord }
  | { type: 'enable'; user: UserRecord }
  | { type: 'revoke'; user: UserRecord }

export function UserManagementPage() {
  const { user: currentUser } = useAuth()

  const [users, setUsers] = useState<UserRecord[]>([])
  const [totalUsers, setTotalUsers] = useState(0)
  const [offset, setOffset] = useState(0)
  const [searchQuery, setSearchQuery] = useState('')
  const [debouncedSearch, setDebouncedSearch] = useState('')
  const [roleFilter, setRoleFilter] = useState<UserRole | ''>('')
  const [statusFilter, setStatusFilter] = useState<UserStatus | ''>('')

  const [isLoading, setIsLoading] = useState(true)
  const [isRefreshing, setIsRefreshing] = useState(false)
  const [loadError, setLoadError] = useState<string | null>(null)
  const [feedback, setFeedback] = useState<{
    tone: 'emerald' | 'rose'
    message: string
  } | null>(null)

  const [isCreateOpen, setIsCreateOpen] = useState(false)
  const [createEmail, setCreateEmail] = useState('')
  const [createDisplayName, setCreateDisplayName] = useState('')
  const [createPassword, setCreatePassword] = useState('')
  const [createRole, setCreateRole] = useState<UserRole>('operator')
  const [createRequirePwChange, setCreateRequirePwChange] = useState(true)
  const [createBusy, setCreateBusy] = useState(false)
  const [createError, setCreateError] = useState<string | null>(null)

  const [editingUser, setEditingUser] = useState<UserRecord | null>(null)
  const [editDisplayName, setEditDisplayName] = useState('')
  const [editRole, setEditRole] = useState<UserRole>('operator')
  const [editBusy, setEditBusy] = useState(false)
  const [editError, setEditError] = useState<string | null>(null)

  const [resetTarget, setResetTarget] = useState<UserRecord | null>(null)
  const [resetNewPassword, setResetNewPassword] = useState('')
  const [resetRequirePwChange, setResetRequirePwChange] = useState(true)
  const [resetBusy, setResetBusy] = useState(false)
  const [resetError, setResetError] = useState<string | null>(null)

  const [confirmAction, setConfirmAction] = useState<ConfirmAction | null>(null)
  const [actionBusy, setActionBusy] = useState(false)
  const [actionError, setActionError] = useState<string | null>(null)

  const abortRef = useRef<AbortController | null>(null)
  const loadedOnceRef = useRef(false)

  useEffect(() => {
    const timer = globalThis.setTimeout(() => {
      setDebouncedSearch(searchQuery.trim())
      setOffset(0)
    }, 180)
    return () => globalThis.clearTimeout(timer)
  }, [searchQuery])

  const loadUsers = useCallback(async () => {
    abortRef.current?.abort()
    const controller = new AbortController()
    abortRef.current = controller
    if (!loadedOnceRef.current) {
      setIsLoading(true)
    } else {
      setIsRefreshing(true)
    }
    setLoadError(null)
    try {
      const res = await listUsers(
        {
          q: debouncedSearch || undefined,
          role: roleFilter || undefined,
          status: statusFilter || undefined,
          limit: PAGE_LIMIT,
          offset,
        },
        { signal: controller.signal },
      )
      if (controller.signal.aborted) return
      loadedOnceRef.current = true
      setUsers(res.items)
      setTotalUsers(res.total)
    } catch (err) {
      if (err instanceof AuthApiClientError && err.isAborted) return
      setLoadError(
        err instanceof Error ? err.message : 'Unable to load user accounts.',
      )
    } finally {
      if (!controller.signal.aborted) {
        setIsLoading(false)
        setIsRefreshing(false)
      }
    }
  }, [debouncedSearch, roleFilter, statusFilter, offset])

  useEffect(() => {
    void loadUsers()
    return () => abortRef.current?.abort()
  }, [loadUsers])

  const handleCreateSubmit = async (e: FormEvent<HTMLFormElement>) => {
    e.preventDefault()
    if (createBusy) return
    setCreateError(null)
    setCreateBusy(true)
    try {
      const created = await createUser({
        email: createEmail.trim(),
        displayName: createDisplayName.trim(),
        password: createPassword,
        role: createRole,
        requirePasswordChange: createRequirePwChange,
      })
      setIsCreateOpen(false)
      setCreateEmail('')
      setCreateDisplayName('')
      setCreatePassword('')
      setCreateRole('operator')
      setCreateRequirePwChange(true)
      setFeedback({
        tone: 'emerald',
        message: `Created ${getRoleDisplayLabel(created.role)} account for ${created.email}.`,
      })
      await loadUsers()
    } catch (err) {
      setCreateError(
        err instanceof Error ? err.message : 'Failed to create user.',
      )
    } finally {
      setCreateBusy(false)
    }
  }

  const openEditModal = (u: UserRecord) => {
    setEditingUser(u)
    setEditDisplayName(u.displayName)
    setEditRole(u.role)
    setEditError(null)
  }

  const handleEditSubmit = async (e: FormEvent<HTMLFormElement>) => {
    e.preventDefault()
    if (!editingUser || editBusy) return
    setEditError(null)
    setEditBusy(true)
    try {
      const updated = await updateUser(editingUser.id, {
        displayName: editDisplayName.trim(),
        role: editRole,
      })
      setEditingUser(null)
      setFeedback({
        tone: 'emerald',
        message: `Updated ${updated.email} (${getRoleDisplayLabel(updated.role)}).`,
      })
      await loadUsers()
    } catch (err) {
      setEditError(
        err instanceof Error ? err.message : 'Unable to update user.',
      )
    } finally {
      setEditBusy(false)
    }
  }

  const handleResetPasswordSubmit = async (e: FormEvent<HTMLFormElement>) => {
    e.preventDefault()
    if (!resetTarget || resetBusy) return
    setResetError(null)
    setResetBusy(true)
    try {
      const updated = await resetUserPassword(resetTarget.id, {
        newPassword: resetNewPassword,
        requirePasswordChange: resetRequirePwChange,
      })
      setResetTarget(null)
      setResetNewPassword('')
      setFeedback({
        tone: 'emerald',
        message: `Reset password and revoked prior sessions for ${updated.email}.`,
      })
      await loadUsers()
    } catch (err) {
      setResetError(
        err instanceof Error ? err.message : 'Unable to reset password.',
      )
    } finally {
      setResetBusy(false)
    }
  }

  const handleConfirmedAction = async () => {
    if (!confirmAction || actionBusy) return
    setActionError(null)
    setActionBusy(true)
    try {
      if (confirmAction.type === 'disable') {
        const res = await disableUser(confirmAction.user.id)
        setFeedback({
          tone: 'emerald',
          message: `Disabled ${res.email} and revoked all active sessions.`,
        })
      } else if (confirmAction.type === 'enable') {
        const res = await enableUser(confirmAction.user.id)
        setFeedback({
          tone: 'emerald',
          message: `Re-enabled account ${res.email}.`,
        })
      } else {
        const res = await revokeUserSessions(confirmAction.user.id)
        setFeedback({
          tone: 'emerald',
          message: `Revoked ${res.revokedCount} active session(s) for ${confirmAction.user.email}.`,
        })
      }
      setConfirmAction(null)
      await loadUsers()
    } catch (err) {
      setActionError(
        err instanceof Error ? err.message : 'Action could not be completed.',
      )
    } finally {
      setActionBusy(false)
    }
  }

  const totalPages = Math.max(1, Math.ceil(totalUsers / PAGE_LIMIT))
  const currentPage = Math.floor(offset / PAGE_LIMIT) + 1

  return (
    <div className="space-y-5">
      <div className="flex flex-col gap-3 border-b border-zinc-200/80 pb-5 dark:border-zinc-800 sm:flex-row sm:items-center sm:justify-between">
        <div>
          <h1 className="text-xl font-semibold tracking-tight text-zinc-950 dark:text-zinc-100 sm:text-2xl">
            User Administration
          </h1>
          <p className="mt-1 text-sm text-zinc-500 dark:text-zinc-400">
            Provision accounts, manage organizational roles, reset passwords, and
            revoke sessions.
          </p>
        </div>
        <div className="flex items-center gap-2">
          <Button
            variant="secondary"
            size="sm"
            disabled={isLoading || isRefreshing}
            onClick={() => void loadUsers()}
            className="dark:border-zinc-700 dark:bg-zinc-900 dark:text-zinc-200"
          >
            <RefreshCw
              className={`h-3.5 w-3.5 ${isRefreshing ? 'animate-spin' : ''}`}
              aria-hidden="true"
            />
            <span>Refresh</span>
          </Button>
          <Button
            variant="primary"
            size="sm"
            onClick={() => {
              setCreateError(null)
              setIsCreateOpen(true)
            }}
          >
            <Plus className="h-3.5 w-3.5" aria-hidden="true" />
            <span>Create User</span>
          </Button>
        </div>
      </div>

      {feedback && (
        <div
          role="status"
          className={`flex items-center justify-between gap-2 rounded-md border px-4 py-2.5 text-xs ${
            feedback.tone === 'emerald'
              ? 'border-emerald-200 bg-emerald-50 text-emerald-800 dark:border-emerald-900/60 dark:bg-emerald-950/30 dark:text-emerald-200'
              : 'border-rose-200 bg-rose-50 text-rose-800 dark:border-rose-900/60 dark:bg-rose-950/30 dark:text-rose-200'
          }`}
        >
          <span className="flex items-center gap-2">
            <CheckCircle2 className="h-4 w-4 shrink-0" aria-hidden="true" />
            {feedback.message}
          </span>
          <button
            type="button"
            onClick={() => setFeedback(null)}
            aria-label="Dismiss notification"
            className="cursor-pointer opacity-70 hover:opacity-100"
          >
            <X className="h-3.5 w-3.5" />
          </button>
        </div>
      )}

      {loadError && (
        <div
          role="alert"
          className="flex items-center gap-2 rounded-md border border-rose-200 bg-rose-50 px-4 py-3 text-xs text-rose-800 dark:border-rose-900/60 dark:bg-rose-950/30 dark:text-rose-200"
        >
          <AlertCircle className="h-4 w-4 shrink-0" aria-hidden="true" />
          <span>{loadError}</span>
        </div>
      )}

      <Card className="dark:border-zinc-800 dark:bg-zinc-900">
        <CardContent className="flex flex-wrap items-center gap-3 p-4">
          <div className="relative min-w-[220px] flex-1">
            <Search
              className="pointer-events-none absolute top-2.5 left-3 h-3.5 w-3.5 text-zinc-400"
              aria-hidden="true"
            />
            <input
              type="search"
              aria-label="Search users"
              placeholder="Search by email or display name…"
              value={searchQuery}
              onChange={(e) => setSearchQuery(e.target.value)}
              className="h-8 w-full rounded-md border border-zinc-200 bg-white pr-3 pl-8 text-xs text-zinc-900 dark:border-zinc-700 dark:bg-zinc-950 dark:text-zinc-100"
            />
          </div>

          <select
            aria-label="Filter by role"
            value={roleFilter}
            onChange={(e) => {
              setRoleFilter(e.target.value as UserRole | '')
              setOffset(0)
            }}
            className="h-8 rounded-md border border-zinc-200 bg-white px-2.5 text-xs text-zinc-800 dark:border-zinc-700 dark:bg-zinc-950 dark:text-zinc-200"
          >
            <option value="">All Roles</option>
            <option value="admin">Administrator</option>
            <option value="operator">Operator</option>
            <option value="viewer">Viewer</option>
          </select>

          <select
            aria-label="Filter by status"
            value={statusFilter}
            onChange={(e) => {
              setStatusFilter(e.target.value as UserStatus | '')
              setOffset(0)
            }}
            className="h-8 rounded-md border border-zinc-200 bg-white px-2.5 text-xs text-zinc-800 dark:border-zinc-700 dark:bg-zinc-950 dark:text-zinc-200"
          >
            <option value="">All Statuses</option>
            <option value="active">Active</option>
            <option value="disabled">Disabled</option>
          </select>
        </CardContent>
      </Card>

      <Card className="dark:border-zinc-800 dark:bg-zinc-900">
        <CardContent className="overflow-x-auto p-0">
          {isLoading ? (
            <div className="flex items-center justify-center gap-2 py-12 text-xs text-zinc-500">
              <Loader2 className="h-4 w-4 animate-spin" aria-hidden="true" />
              <span>Loading user accounts…</span>
            </div>
          ) : users.length === 0 ? (
            <div className="flex flex-col items-center justify-center gap-2 py-12 text-center text-xs text-zinc-500">
              <Users className="h-6 w-6 text-zinc-400" aria-hidden="true" />
              <span>No user accounts match the current filters.</span>
            </div>
          ) : (
            <table className="w-full border-collapse text-left text-xs">
              <thead>
                <tr className="border-b border-zinc-100 bg-zinc-50/70 text-[11px] font-medium tracking-wider text-zinc-500 uppercase dark:border-zinc-800 dark:bg-zinc-950 dark:text-zinc-400">
                  <th className="px-4 py-2.5">User</th>
                  <th className="px-3 py-2.5">Role</th>
                  <th className="px-3 py-2.5">Status</th>
                  <th className="px-3 py-2.5">Last Login</th>
                  <th className="px-3 py-2.5">Created</th>
                  <th className="px-4 py-2.5 text-right">Actions</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-zinc-100 dark:divide-zinc-800">
                {users.map((u) => {
                  const isSelf = currentUser?.id === u.id
                  return (
                    <tr key={u.id} className="hover:bg-zinc-50/60 dark:hover:bg-zinc-950/60">
                      <td className="px-4 py-3">
                        <div className="flex items-center gap-2">
                          <span className="font-medium text-zinc-950 dark:text-zinc-100">
                            {u.displayName}
                          </span>
                          {isSelf && <Badge tone="emerald">You</Badge>}
                          {u.mustChangePassword && (
                            <Badge tone="amber">Password Reset Required</Badge>
                          )}
                        </div>
                        <div className="mt-0.5 font-mono text-[11px] text-zinc-500 dark:text-zinc-400">
                          {u.email}
                        </div>
                      </td>
                      <td className="px-3 py-3">
                        <Badge tone={getRoleBadgeTone(u.role)}>
                          {getRoleDisplayLabel(u.role)}
                        </Badge>
                      </td>
                      <td className="px-3 py-3">
                        <Badge
                          tone={u.status === 'active' ? 'emerald' : 'rose'}
                          dot
                        >
                          {u.status === 'active' ? 'Active' : 'Disabled'}
                        </Badge>
                      </td>
                      <td className="px-3 py-3 text-zinc-600 dark:text-zinc-400">
                        {u.lastLoginAt
                          ? formatPipelineTimestamp(u.lastLoginAt)
                          : 'Never'}
                      </td>
                      <td className="px-3 py-3 text-zinc-600 dark:text-zinc-400">
                        {formatPipelineTimestamp(u.createdAt)}
                      </td>
                      <td className="px-4 py-3">
                        <div className="flex items-center justify-end gap-1.5">
                          <Button
                            variant="secondary"
                            size="sm"
                            onClick={() => openEditModal(u)}
                            title="Edit display name or role"
                          >
                            <Pencil className="h-3 w-3" aria-hidden="true" />
                            <span>Edit</span>
                          </Button>
                          <Button
                            variant="secondary"
                            size="sm"
                            onClick={() => {
                              setResetTarget(u)
                              setResetNewPassword('')
                              setResetRequirePwChange(true)
                              setResetError(null)
                            }}
                            title="Reset password"
                          >
                            <KeyRound className="h-3 w-3" aria-hidden="true" />
                            <span>Reset PW</span>
                          </Button>
                          <Button
                            variant="secondary"
                            size="sm"
                            onClick={() => {
                              setActionError(null)
                              setConfirmAction({ type: 'revoke', user: u })
                            }}
                            title="Revoke active sessions"
                          >
                            <ShieldOff className="h-3 w-3" aria-hidden="true" />
                            <span>Revoke</span>
                          </Button>
                          {u.status === 'active' ? (
                            <Button
                              variant="secondary"
                              size="sm"
                              onClick={() => {
                                setActionError(null)
                                setConfirmAction({ type: 'disable', user: u })
                              }}
                              className="border-rose-200 text-rose-700 hover:bg-rose-50 dark:border-rose-900 dark:text-rose-400"
                            >
                              <UserX className="h-3 w-3" aria-hidden="true" />
                              <span>Disable</span>
                            </Button>
                          ) : (
                            <Button
                              variant="secondary"
                              size="sm"
                              onClick={() => {
                                setActionError(null)
                                setConfirmAction({ type: 'enable', user: u })
                              }}
                              className="border-emerald-200 text-emerald-700 hover:bg-emerald-50 dark:border-emerald-900 dark:text-emerald-400"
                            >
                              <UserCheck className="h-3 w-3" aria-hidden="true" />
                              <span>Enable</span>
                            </Button>
                          )}
                        </div>
                      </td>
                    </tr>
                  )
                })}
              </tbody>
            </table>
          )}
        </CardContent>
      </Card>

      {totalUsers > PAGE_LIMIT && (
        <div className="flex items-center justify-between text-xs text-zinc-600 dark:text-zinc-400">
          <span>
            Page {currentPage} of {totalPages} ({totalUsers} users)
          </span>
          <div className="flex items-center gap-2">
            <Button
              variant="secondary"
              size="sm"
              disabled={offset === 0}
              onClick={() => setOffset((p) => Math.max(0, p - PAGE_LIMIT))}
            >
              <ChevronLeft className="h-3.5 w-3.5" aria-hidden="true" />
              <span>Previous</span>
            </Button>
            <Button
              variant="secondary"
              size="sm"
              disabled={offset + PAGE_LIMIT >= totalUsers}
              onClick={() => setOffset((p) => p + PAGE_LIMIT)}
            >
              <span>Next</span>
              <ChevronRight className="h-3.5 w-3.5" aria-hidden="true" />
            </Button>
          </div>
        </div>
      )}

      {/* Create User Modal */}
      {isCreateOpen && (
        <div
          className="fixed inset-0 z-50 flex items-center justify-center bg-zinc-950/45 p-4"
          role="dialog"
          aria-modal="true"
          aria-labelledby="create-user-title"
        >
          <Card className="w-full max-w-md dark:border-zinc-800 dark:bg-zinc-900">
            <CardContent className="space-y-4 p-5">
              <div className="flex items-center justify-between">
                <h2
                  id="create-user-title"
                  className="text-base font-semibold text-zinc-950 dark:text-zinc-100"
                >
                  Create User Account
                </h2>
                <button
                  type="button"
                  onClick={() => setIsCreateOpen(false)}
                  aria-label="Close create user dialog"
                  className="cursor-pointer rounded p-1 text-zinc-400 hover:text-zinc-700 dark:hover:text-zinc-200"
                >
                  <X className="h-4 w-4" />
                </button>
              </div>

              {createError && (
                <div
                  role="alert"
                  className="rounded border border-rose-200 bg-rose-50 px-3 py-2 text-xs text-rose-800 dark:border-rose-900/60 dark:bg-rose-950/30 dark:text-rose-200"
                >
                  {createError}
                </div>
              )}

              <form onSubmit={(e) => void handleCreateSubmit(e)} className="space-y-3 text-xs">
                <div>
                  <label htmlFor="cu-email" className="mb-1 block font-medium">
                    Email
                  </label>
                  <input
                    id="cu-email"
                    type="email"
                    required
                    value={createEmail}
                    onChange={(e) => setCreateEmail(e.target.value)}
                    className="h-8 w-full rounded-md border border-zinc-200 bg-white px-2.5 dark:border-zinc-700 dark:bg-zinc-950"
                  />
                </div>
                <div>
                  <label htmlFor="cu-name" className="mb-1 block font-medium">
                    Display Name
                  </label>
                  <input
                    id="cu-name"
                    type="text"
                    required
                    value={createDisplayName}
                    onChange={(e) => setCreateDisplayName(e.target.value)}
                    className="h-8 w-full rounded-md border border-zinc-200 bg-white px-2.5 dark:border-zinc-700 dark:bg-zinc-950"
                  />
                </div>
                <div>
                  <label htmlFor="cu-role" className="mb-1 block font-medium">
                    Role
                  </label>
                  <select
                    id="cu-role"
                    value={createRole}
                    onChange={(e) => setCreateRole(e.target.value as UserRole)}
                    className="h-8 w-full rounded-md border border-zinc-200 bg-white px-2.5 dark:border-zinc-700 dark:bg-zinc-950"
                  >
                    <option value="admin">Administrator</option>
                    <option value="operator">Operator</option>
                    <option value="viewer">Viewer</option>
                  </select>
                </div>
                <div>
                  <label htmlFor="cu-password" className="mb-1 block font-medium">
                    Initial Password (min 12 chars)
                  </label>
                  <input
                    id="cu-password"
                    type="password"
                    required
                    value={createPassword}
                    onChange={(e) => setCreatePassword(e.target.value)}
                    className="h-8 w-full rounded-md border border-zinc-200 bg-white px-2.5 dark:border-zinc-700 dark:bg-zinc-950"
                  />
                </div>
                <label className="flex items-center gap-2 pt-1">
                  <input
                    type="checkbox"
                    checked={createRequirePwChange}
                    onChange={(e) => setCreateRequirePwChange(e.target.checked)}
                  />
                  <span>Require password change on first login</span>
                </label>

                <div className="flex justify-end gap-2 pt-2">
                  <Button
                    type="button"
                    variant="secondary"
                    size="sm"
                    onClick={() => setIsCreateOpen(false)}
                  >
                    Cancel
                  </Button>
                  <Button type="submit" variant="primary" size="sm" disabled={createBusy}>
                    {createBusy ? 'Creating…' : 'Create Account'}
                  </Button>
                </div>
              </form>
            </CardContent>
          </Card>
        </div>
      )}

      {/* Edit User Modal */}
      {editingUser && (
        <div
          className="fixed inset-0 z-50 flex items-center justify-center bg-zinc-950/45 p-4"
          role="dialog"
          aria-modal="true"
          aria-labelledby="edit-user-title"
        >
          <Card className="w-full max-w-md dark:border-zinc-800 dark:bg-zinc-900">
            <CardContent className="space-y-4 p-5">
              <div className="flex items-center justify-between">
                <h2
                  id="edit-user-title"
                  className="text-base font-semibold text-zinc-950 dark:text-zinc-100"
                >
                  Edit User — {editingUser.email}
                </h2>
                <button
                  type="button"
                  onClick={() => setEditingUser(null)}
                  aria-label="Close edit user dialog"
                  className="cursor-pointer rounded p-1 text-zinc-400 hover:text-zinc-700 dark:hover:text-zinc-200"
                >
                  <X className="h-4 w-4" />
                </button>
              </div>

              {editError && (
                <div
                  role="alert"
                  className="rounded border border-rose-200 bg-rose-50 px-3 py-2 text-xs text-rose-800 dark:border-rose-900/60 dark:bg-rose-950/30 dark:text-rose-200"
                >
                  {editError}
                </div>
              )}

              <form onSubmit={(e) => void handleEditSubmit(e)} className="space-y-3 text-xs">
                <div>
                  <label htmlFor="eu-name" className="mb-1 block font-medium">
                    Display Name
                  </label>
                  <input
                    id="eu-name"
                    type="text"
                    required
                    value={editDisplayName}
                    onChange={(e) => setEditDisplayName(e.target.value)}
                    className="h-8 w-full rounded-md border border-zinc-200 bg-white px-2.5 dark:border-zinc-700 dark:bg-zinc-950"
                  />
                </div>
                <div>
                  <label htmlFor="eu-role" className="mb-1 block font-medium">
                    Role (role changes revoke active sessions)
                  </label>
                  <select
                    id="eu-role"
                    value={editRole}
                    onChange={(e) => setEditRole(e.target.value as UserRole)}
                    className="h-8 w-full rounded-md border border-zinc-200 bg-white px-2.5 dark:border-zinc-700 dark:bg-zinc-950"
                  >
                    <option value="admin">Administrator</option>
                    <option value="operator">Operator</option>
                    <option value="viewer">Viewer</option>
                  </select>
                </div>

                <div className="flex justify-end gap-2 pt-2">
                  <Button
                    type="button"
                    variant="secondary"
                    size="sm"
                    onClick={() => setEditingUser(null)}
                  >
                    Cancel
                  </Button>
                  <Button type="submit" variant="primary" size="sm" disabled={editBusy}>
                    {editBusy ? 'Saving…' : 'Save Changes'}
                  </Button>
                </div>
              </form>
            </CardContent>
          </Card>
        </div>
      )}

      {/* Admin Reset Password Modal */}
      {resetTarget && (
        <div
          className="fixed inset-0 z-50 flex items-center justify-center bg-zinc-950/45 p-4"
          role="dialog"
          aria-modal="true"
          aria-labelledby="reset-pw-title"
        >
          <Card className="w-full max-w-md dark:border-zinc-800 dark:bg-zinc-900">
            <CardContent className="space-y-4 p-5">
              <div className="flex items-center justify-between">
                <h2
                  id="reset-pw-title"
                  className="text-base font-semibold text-zinc-950 dark:text-zinc-100"
                >
                  Reset Password — {resetTarget.email}
                </h2>
                <button
                  type="button"
                  onClick={() => setResetTarget(null)}
                  aria-label="Close reset password dialog"
                  className="cursor-pointer rounded p-1 text-zinc-400 hover:text-zinc-700 dark:hover:text-zinc-200"
                >
                  <X className="h-4 w-4" />
                </button>
              </div>
              <p className="text-xs text-zinc-500 dark:text-zinc-400">
                Resetting this password will immediately revoke all active
                sessions for this user.
              </p>

              {resetError && (
                <div
                  role="alert"
                  className="rounded border border-rose-200 bg-rose-50 px-3 py-2 text-xs text-rose-800 dark:border-rose-900/60 dark:bg-rose-950/30 dark:text-rose-200"
                >
                  {resetError}
                </div>
              )}

              <form onSubmit={(e) => void handleResetPasswordSubmit(e)} className="space-y-3 text-xs">
                <div>
                  <label htmlFor="rp-new-pw" className="mb-1 block font-medium">
                    New Temporary Password (min 12 chars)
                  </label>
                  <input
                    id="rp-new-pw"
                    type="password"
                    required
                    value={resetNewPassword}
                    onChange={(e) => setResetNewPassword(e.target.value)}
                    className="h-8 w-full rounded-md border border-zinc-200 bg-white px-2.5 dark:border-zinc-700 dark:bg-zinc-950"
                  />
                </div>
                <label className="flex items-center gap-2 pt-1">
                  <input
                    type="checkbox"
                    checked={resetRequirePwChange}
                    onChange={(e) => setResetRequirePwChange(e.target.checked)}
                  />
                  <span>Require user to change password on next login</span>
                </label>

                <div className="flex justify-end gap-2 pt-2">
                  <Button
                    type="button"
                    variant="secondary"
                    size="sm"
                    onClick={() => setResetTarget(null)}
                  >
                    Cancel
                  </Button>
                  <Button type="submit" variant="primary" size="sm" disabled={resetBusy}>
                    {resetBusy ? 'Resetting…' : 'Confirm Password Reset'}
                  </Button>
                </div>
              </form>
            </CardContent>
          </Card>
        </div>
      )}

      {/* Confirmation Dialog for Disable / Enable / Revoke */}
      {confirmAction && (
        <div
          className="fixed inset-0 z-50 flex items-center justify-center bg-zinc-950/45 p-4"
          role="dialog"
          aria-modal="true"
          aria-labelledby="confirm-user-action-title"
        >
          <Card className="w-full max-w-md dark:border-zinc-800 dark:bg-zinc-900">
            <CardContent className="space-y-4 p-5">
              <h2
                id="confirm-user-action-title"
                className="text-base font-semibold text-zinc-950 dark:text-zinc-100"
              >
                {confirmAction.type === 'disable'
                  ? `Disable Account: ${confirmAction.user.email}`
                  : confirmAction.type === 'enable'
                    ? `Enable Account: ${confirmAction.user.email}`
                    : `Revoke Sessions: ${confirmAction.user.email}`}
              </h2>
              <p className="text-xs leading-relaxed text-zinc-600 dark:text-zinc-400">
                {confirmAction.type === 'disable'
                  ? 'Disabling this account immediately revokes all active sessions and prevents future logins while preserving historical audit records.'
                  : confirmAction.type === 'enable'
                    ? 'Re-enabling allows this user to authenticate again with their existing credentials.'
                    : 'All active browser sessions for this user will be terminated immediately.'}
              </p>

              {actionError && (
                <div
                  role="alert"
                  className="rounded border border-rose-200 bg-rose-50 px-3 py-2 text-xs text-rose-800 dark:border-rose-900/60 dark:bg-rose-950/30 dark:text-rose-200"
                >
                  {actionError}
                </div>
              )}

              <div className="flex justify-end gap-2">
                <Button
                  type="button"
                  variant="secondary"
                  size="sm"
                  disabled={actionBusy}
                  onClick={() => setConfirmAction(null)}
                >
                  Cancel
                </Button>
                <Button
                  type="button"
                  variant="primary"
                  size="sm"
                  disabled={actionBusy}
                  onClick={() => void handleConfirmedAction()}
                >
                  {actionBusy ? 'Applying…' : 'Confirm'}
                </Button>
              </div>
            </CardContent>
          </Card>
        </div>
      )}
    </div>
  )
}
