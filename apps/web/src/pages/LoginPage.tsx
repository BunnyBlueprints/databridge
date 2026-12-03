import { useState, type FormEvent } from 'react'
import {
  AlertCircle,
  KeyRound,
  Loader2,
  Moon,
  RefreshCw,
  ShieldAlert,
  Sun,
} from 'lucide-react'
import { Navigate, useNavigate, useSearchParams } from 'react-router-dom'
import { useAuth } from '../components/auth/AuthContext.tsx'
import { sanitizeNextPath } from '../components/auth/authRouting.ts'
import { useWorkspace } from '../components/layout/WorkspaceContext.tsx'
import { Button } from '../components/ui/Button.tsx'
import { Card, CardContent } from '../components/ui/Card.tsx'
import { AuthApiClientError } from '../services/authService.ts'

export function LoginPage() {
  const {
    isLoading,
    initialized,
    authenticated,
    user,
    sessionNotice,
    clearSessionNotice,
    signIn,
    refreshAuth,
  } = useAuth()
  const { theme, toggleTheme } = useWorkspace()
  const navigate = useNavigate()
  const [searchParams] = useSearchParams()

  const [email, setEmail] = useState('')
  const [password, setPassword] = useState('')
  const [submitting, setSubmitting] = useState(false)
  const [checkingSetup, setCheckingSetup] = useState(false)
  const [error, setError] = useState<string | null>(null)

  const nextPath = sanitizeNextPath(searchParams.get('next'))

  if (!isLoading && authenticated && user) {
    if (user.mustChangePassword) {
      return <Navigate to="/change-password" replace />
    }
    return <Navigate to={nextPath} replace />
  }

  const handleSubmit = async (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault()
    if (submitting) return
    setError(null)
    clearSessionNotice()
    if (!email.trim() || !password) {
      setError('Enter both your email address and password.')
      return
    }
    setSubmitting(true)
    try {
      const signedInUser = await signIn(email.trim(), password)
      setPassword('')
      if (signedInUser.mustChangePassword) {
        navigate('/change-password', { replace: true })
      } else {
        navigate(nextPath, { replace: true })
      }
    } catch (err) {
      if (err instanceof AuthApiClientError) {
        setError(err.message)
      } else {
        setError('Unable to sign in. Please try again.')
      }
    } finally {
      setSubmitting(false)
    }
  }

  const handleRecheckSetup = async () => {
    setCheckingSetup(true)
    try {
      await refreshAuth()
    } finally {
      setCheckingSetup(false)
    }
  }

  return (
    <div className="flex min-h-screen flex-col justify-center bg-[var(--db-bg)] px-4 py-10 text-[var(--db-text-primary)]">
      <div className="mx-auto w-full max-w-md space-y-5">
        <div className="flex items-center justify-between">
          <div className="flex items-center gap-2.5">
            <div className="flex h-8 w-8 items-center justify-center rounded-md bg-emerald-600 text-white">
              <svg width="18" height="18" viewBox="0 0 16 16" fill="none" aria-hidden="true">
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
            <div>
              <div className="text-base font-semibold tracking-tight text-zinc-950 dark:text-zinc-100">
                DataBridge
              </div>
              <div className="text-xs text-zinc-500 dark:text-zinc-400">
                Self-Hosted Control Plane
              </div>
            </div>
          </div>

          <button
            type="button"
            onClick={toggleTheme}
            aria-label={theme === 'dark' ? 'Switch to light theme' : 'Switch to dark theme'}
            className="inline-flex h-8 w-8 cursor-pointer items-center justify-center rounded-md border border-zinc-200 bg-white text-zinc-600 hover:bg-zinc-50 focus-visible:ring-2 focus-visible:ring-emerald-600 focus-visible:outline-none dark:border-zinc-800 dark:bg-zinc-900 dark:text-zinc-300 dark:hover:bg-zinc-800"
          >
            {theme === 'dark' ? (
              <Sun className="h-4 w-4 text-amber-400" aria-hidden="true" />
            ) : (
              <Moon className="h-4 w-4" aria-hidden="true" />
            )}
          </button>
        </div>

        {!isLoading && !initialized && (
          <div
            role="status"
            className="rounded-lg border border-amber-300 bg-amber-50 p-4 text-xs text-amber-950 dark:border-amber-800/70 dark:bg-amber-950/30 dark:text-amber-200"
          >
            <div className="flex items-start gap-2.5">
              <ShieldAlert className="mt-0.5 h-4 w-4 shrink-0" aria-hidden="true" />
              <div className="space-y-2">
                <div className="font-semibold">
                  Administrator Initialization Required
                </div>
                <p className="leading-relaxed">
                  No active administrator exists yet. For security, initial
                  administrators must be provisioned via the server CLI rather
                  than the browser:
                </p>
                <pre className="overflow-x-auto rounded border border-amber-200 bg-white/80 px-2.5 py-1.5 font-mono text-[11px] text-zinc-900 dark:border-amber-900/60 dark:bg-zinc-950 dark:text-zinc-100">
                  cd apps/api && uv run python -m app.cli.users create-admin
                </pre>
                <Button
                  type="button"
                  variant="secondary"
                  size="sm"
                  disabled={checkingSetup}
                  onClick={() => void handleRecheckSetup()}
                  className="dark:border-amber-800 dark:bg-zinc-900 dark:text-amber-100"
                >
                  <RefreshCw
                    className={`h-3.5 w-3.5 ${checkingSetup ? 'animate-spin' : ''}`}
                    aria-hidden="true"
                  />
                  <span>Check Setup Status</span>
                </Button>
              </div>
            </div>
          </div>
        )}

        <Card className="dark:border-zinc-800 dark:bg-zinc-900">
          <CardContent className="space-y-4 p-6">
            <div>
              <h1 className="text-lg font-semibold text-zinc-950 dark:text-zinc-100">
                Sign in to DataBridge
              </h1>
              <p className="mt-1 text-xs text-zinc-500 dark:text-zinc-400">
                Authenticate with your organization account to manage or monitor
                data pipelines.
              </p>
            </div>

            {sessionNotice && (
              <div
                role="status"
                className="flex items-start gap-2 rounded-md border border-amber-200 bg-amber-50 px-3 py-2 text-xs text-amber-900 dark:border-amber-900/60 dark:bg-amber-950/30 dark:text-amber-200"
              >
                <AlertCircle className="mt-0.5 h-3.5 w-3.5 shrink-0" aria-hidden="true" />
                <span>{sessionNotice}</span>
              </div>
            )}

            {error && (
              <div
                role="alert"
                className="flex items-start gap-2 rounded-md border border-rose-200 bg-rose-50 px-3 py-2 text-xs text-rose-800 dark:border-rose-900/60 dark:bg-rose-950/30 dark:text-rose-200"
              >
                <AlertCircle className="mt-0.5 h-3.5 w-3.5 shrink-0" aria-hidden="true" />
                <span>{error}</span>
              </div>
            )}

            <form onSubmit={(e) => void handleSubmit(e)} className="space-y-3.5" noValidate>
              <div>
                <label
                  htmlFor="login-email"
                  className="mb-1 block text-xs font-medium text-zinc-700 dark:text-zinc-300"
                >
                  Email address
                </label>
                <input
                  id="login-email"
                  name="email"
                  type="email"
                  autoComplete="email"
                  required
                  value={email}
                  onChange={(e) => setEmail(e.target.value)}
                  disabled={submitting}
                  placeholder="operator@example.com"
                  className="h-9 w-full rounded-md border border-zinc-200 bg-white px-3 text-sm text-zinc-900 placeholder:text-zinc-400 focus:border-emerald-600 focus:ring-2 focus:ring-emerald-600/20 focus:outline-none dark:border-zinc-700 dark:bg-zinc-950 dark:text-zinc-100"
                />
              </div>

              <div>
                <label
                  htmlFor="login-password"
                  className="mb-1 block text-xs font-medium text-zinc-700 dark:text-zinc-300"
                >
                  Password
                </label>
                <input
                  id="login-password"
                  name="password"
                  type="password"
                  autoComplete="current-password"
                  required
                  value={password}
                  onChange={(e) => setPassword(e.target.value)}
                  disabled={submitting}
                  className="h-9 w-full rounded-md border border-zinc-200 bg-white px-3 text-sm text-zinc-900 placeholder:text-zinc-400 focus:border-emerald-600 focus:ring-2 focus:ring-emerald-600/20 focus:outline-none dark:border-zinc-700 dark:bg-zinc-950 dark:text-zinc-100"
                />
              </div>

              <Button
                type="submit"
                variant="primary"
                size="md"
                disabled={submitting || !initialized}
                className="w-full"
              >
                {submitting ? (
                  <>
                    <Loader2 className="h-4 w-4 animate-spin" aria-hidden="true" />
                    <span>Signing in…</span>
                  </>
                ) : (
                  <>
                    <KeyRound className="h-4 w-4" aria-hidden="true" />
                    <span>Sign In</span>
                  </>
                )}
              </Button>
            </form>
          </CardContent>
        </Card>

        <p className="text-center text-[11px] text-zinc-500 dark:text-zinc-400">
          Sessions are persisted server-side with HttpOnly cookies and CSRF
          protection.
        </p>
      </div>
    </div>
  )
}
