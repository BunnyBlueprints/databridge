import { useState, type FormEvent } from 'react'
import { AlertCircle, CheckCircle2, KeyRound, Loader2, ShieldAlert } from 'lucide-react'
import { useNavigate } from 'react-router-dom'
import { useAuth } from '../components/auth/AuthContext.tsx'
import { Button } from '../components/ui/Button.tsx'
import {
  Card,
  CardContent,
  CardDescription,
  CardHeader,
  CardTitle,
} from '../components/ui/Card.tsx'
import { AuthApiClientError, changeOwnPassword } from '../services/authService.ts'

export function ChangePasswordPage() {
  const { user, markPasswordChanged } = useAuth()
  const navigate = useNavigate()

  const [currentPassword, setCurrentPassword] = useState('')
  const [newPassword, setNewPassword] = useState('')
  const [confirmPassword, setConfirmPassword] = useState('')
  const [submitting, setSubmitting] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [success, setSuccess] = useState<string | null>(null)

  const mustChange = Boolean(user?.mustChangePassword)

  const handleSubmit = async (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault()
    if (submitting) return
    setError(null)
    setSuccess(null)

    if (!currentPassword || !newPassword || !confirmPassword) {
      setError('Complete all password fields.')
      return
    }
    if (newPassword !== confirmPassword) {
      setError('New password and confirmation do not match.')
      return
    }
    if (newPassword.length < 12) {
      setError('New password must be at least 12 characters long.')
      return
    }

    setSubmitting(true)
    try {
      const updatedUser = await changeOwnPassword(currentPassword, newPassword)
      markPasswordChanged(updatedUser)
      setCurrentPassword('')
      setNewPassword('')
      setConfirmPassword('')
      setSuccess('Password updated successfully. Active session rotated.')
      if (mustChange) {
        navigate('/', { replace: true })
      }
    } catch (err) {
      if (err instanceof AuthApiClientError) {
        setError(err.message)
      } else {
        setError('Unable to change password. Please try again.')
      }
    } finally {
      setSubmitting(false)
    }
  }

  return (
    <div className="mx-auto max-w-lg space-y-5">
      <div className="border-b border-zinc-200/80 pb-4 dark:border-zinc-800">
        <h1 className="text-xl font-semibold tracking-tight text-zinc-950 dark:text-zinc-100">
          Change Password
        </h1>
        <p className="mt-1 text-xs text-zinc-500 dark:text-zinc-400">
          Update the password for {user?.email ?? 'your account'}. Other active
          sessions will be revoked automatically.
        </p>
      </div>

      {mustChange && (
        <div
          role="status"
          className="flex items-start gap-2.5 rounded-lg border border-amber-300 bg-amber-50 p-3.5 text-xs text-amber-950 dark:border-amber-800/70 dark:bg-amber-950/30 dark:text-amber-200"
        >
          <ShieldAlert className="mt-0.5 h-4 w-4 shrink-0" aria-hidden="true" />
          <div>
            <div className="font-semibold">Password Change Required</div>
            <p className="mt-0.5 leading-relaxed">
              Your account requires a password update before accessing the rest
              of DataBridge.
            </p>
          </div>
        </div>
      )}

      <Card className="dark:border-zinc-800 dark:bg-zinc-900">
        <CardHeader>
          <div>
            <CardTitle>Account Credentials</CardTitle>
            <CardDescription>
              Use at least 12 characters (long passphrases supported, up to 128
              characters).
            </CardDescription>
          </div>
          <KeyRound className="h-4 w-4 text-zinc-400" aria-hidden="true" />
        </CardHeader>
        <CardContent className="p-5">
          <form onSubmit={(e) => void handleSubmit(e)} className="space-y-4" noValidate>
            {error && (
              <div
                role="alert"
                className="flex items-start gap-2 rounded-md border border-rose-200 bg-rose-50 px-3 py-2 text-xs text-rose-800 dark:border-rose-900/60 dark:bg-rose-950/30 dark:text-rose-200"
              >
                <AlertCircle className="mt-0.5 h-3.5 w-3.5 shrink-0" aria-hidden="true" />
                <span>{error}</span>
              </div>
            )}

            {success && (
              <div
                role="status"
                className="flex items-start gap-2 rounded-md border border-emerald-200 bg-emerald-50 px-3 py-2 text-xs text-emerald-800 dark:border-emerald-900/60 dark:bg-emerald-950/30 dark:text-emerald-200"
              >
                <CheckCircle2 className="mt-0.5 h-3.5 w-3.5 shrink-0" aria-hidden="true" />
                <span>{success}</span>
              </div>
            )}

            <div>
              <label
                htmlFor="cp-current-password"
                className="mb-1 block text-xs font-medium text-zinc-700 dark:text-zinc-300"
              >
                Current Password
              </label>
              <input
                id="cp-current-password"
                type="password"
                autoComplete="current-password"
                required
                value={currentPassword}
                onChange={(e) => setCurrentPassword(e.target.value)}
                disabled={submitting}
                className="h-9 w-full rounded-md border border-zinc-200 bg-white px-3 text-sm text-zinc-900 focus:border-emerald-600 focus:ring-2 focus:ring-emerald-600/20 focus:outline-none dark:border-zinc-700 dark:bg-zinc-950 dark:text-zinc-100"
              />
            </div>

            <div>
              <label
                htmlFor="cp-new-password"
                className="mb-1 block text-xs font-medium text-zinc-700 dark:text-zinc-300"
              >
                New Password
              </label>
              <input
                id="cp-new-password"
                type="password"
                autoComplete="new-password"
                required
                value={newPassword}
                onChange={(e) => setNewPassword(e.target.value)}
                disabled={submitting}
                className="h-9 w-full rounded-md border border-zinc-200 bg-white px-3 text-sm text-zinc-900 focus:border-emerald-600 focus:ring-2 focus:ring-emerald-600/20 focus:outline-none dark:border-zinc-700 dark:bg-zinc-950 dark:text-zinc-100"
              />
            </div>

            <div>
              <label
                htmlFor="cp-confirm-password"
                className="mb-1 block text-xs font-medium text-zinc-700 dark:text-zinc-300"
              >
                Confirm New Password
              </label>
              <input
                id="cp-confirm-password"
                type="password"
                autoComplete="new-password"
                required
                value={confirmPassword}
                onChange={(e) => setConfirmPassword(e.target.value)}
                disabled={submitting}
                className="h-9 w-full rounded-md border border-zinc-200 bg-white px-3 text-sm text-zinc-900 focus:border-emerald-600 focus:ring-2 focus:ring-emerald-600/20 focus:outline-none dark:border-zinc-700 dark:bg-zinc-950 dark:text-zinc-100"
              />
            </div>

            <div className="flex justify-end pt-1">
              <Button type="submit" variant="primary" size="md" disabled={submitting}>
                {submitting ? (
                  <>
                    <Loader2 className="h-4 w-4 animate-spin" aria-hidden="true" />
                    <span>Updating…</span>
                  </>
                ) : (
                  <span>Update Password</span>
                )}
              </Button>
            </div>
          </form>
        </CardContent>
      </Card>
    </div>
  )
}
