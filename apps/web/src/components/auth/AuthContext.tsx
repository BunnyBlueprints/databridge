import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useState,
} from 'react'
import type { ReactNode } from 'react'
import {
  registerUnauthorizedHandler,
  setCsrfToken,
} from '../../services/apiClientUtils.ts'
import {
  getAuthStatus,
  getCurrentUser,
  loginWithPassword,
  logoutSession,
} from '../../services/authService.ts'
import type {
  AuthSessionInfo,
  Permission,
  UserRecord,
} from '../../types/auth.ts'

export interface AuthContextValue {
  isLoading: boolean
  initialized: boolean
  authenticated: boolean
  user: UserRecord | null
  permissions: string[]
  session: AuthSessionInfo | null
  sessionNotice: string | null
  clearSessionNotice: () => void
  hasPermission: (permission: Permission | string) => boolean
  refreshAuth: () => Promise<void>
  signIn: (email: string, password: string) => Promise<UserRecord>
  signOut: () => Promise<void>
  markPasswordChanged: (updatedUser: UserRecord) => void
}

const AuthContext = createContext<AuthContextValue | null>(null)

export function AuthProvider({ children }: { children: ReactNode }) {
  const [isLoading, setIsLoading] = useState(true)
  const [initialized, setInitialized] = useState(true)
  const [user, setUser] = useState<UserRecord | null>(null)
  const [permissions, setPermissions] = useState<string[]>([])
  const [session, setSession] = useState<AuthSessionInfo | null>(null)
  const [sessionNotice, setSessionNotice] = useState<string | null>(null)

  const refreshAuth = useCallback(async () => {
    setIsLoading(true)
    try {
      const status = await getAuthStatus()
      setInitialized(status.initialized)
      if (!status.authenticated) {
        setUser(null)
        setPermissions([])
        setSession(null)
        return
      }
      const me = await getCurrentUser()
      setInitialized(me.initialized)
      setUser(me.user)
      setPermissions(me.permissions)
      setSession(me.session ?? null)
    } catch {
      setUser(null)
      setPermissions([])
      setSession(null)
    } finally {
      setIsLoading(false)
    }
  }, [])

  useEffect(() => {
    void refreshAuth()
  }, [refreshAuth])

  useEffect(() => {
    registerUnauthorizedHandler(() => {
      setUser((prev) => {
        if (prev !== null) {
          setSessionNotice(
            'Your session expired or was revoked. Please sign in again.',
          )
        }
        return null
      })
      setPermissions([])
      setSession(null)
      setCsrfToken(null)
    })
    return () => registerUnauthorizedHandler(null)
  }, [])

  const signIn = useCallback(async (email: string, password: string) => {
    const res = await loginWithPassword(email, password)
    setInitialized(true)
    setUser(res.user)
    setPermissions(res.permissions)
    setSession(res.session ?? null)
    setSessionNotice(null)
    return res.user
  }, [])

  const signOut = useCallback(async () => {
    try {
      await logoutSession()
    } catch {
      // Clear local session state even if server session was already revoked/expired.
    } finally {
      setUser(null)
      setPermissions([])
      setSession(null)
      setSessionNotice(null)
    }
  }, [])

  const markPasswordChanged = useCallback((updatedUser: UserRecord) => {
    setUser(updatedUser)
  }, [])

  const clearSessionNotice = useCallback(() => {
    setSessionNotice(null)
  }, [])

  const permissionSet = useMemo(() => new Set(permissions), [permissions])
  const hasPermission = useCallback(
    (permission: Permission | string) => permissionSet.has(permission),
    [permissionSet],
  )

  const value = useMemo<AuthContextValue>(
    () => ({
      isLoading,
      initialized,
      authenticated: user !== null,
      user,
      permissions,
      session,
      sessionNotice,
      clearSessionNotice,
      hasPermission,
      refreshAuth,
      signIn,
      signOut,
      markPasswordChanged,
    }),
    [
      isLoading,
      initialized,
      user,
      permissions,
      session,
      sessionNotice,
      clearSessionNotice,
      hasPermission,
      refreshAuth,
      signIn,
      signOut,
      markPasswordChanged,
    ],
  )

  return <AuthContext.Provider value={value}>{children}</AuthContext.Provider>
}

// eslint-disable-next-line react-refresh/only-export-components
export function useAuth(): AuthContextValue {
  const ctx = useContext(AuthContext)
  if (!ctx) {
    throw new Error('useAuth must be used within AuthProvider')
  }
  return ctx
}
