import type { UserRole } from '../../types/auth.ts'

/**
 * Sanitize post-login internal redirect targets to prevent open redirects or login loops.
 */
export function sanitizeNextPath(rawNext: string | null | undefined): string {
  if (typeof rawNext !== 'string') return '/'
  const trimmed = rawNext.trim()
  if (
    !trimmed ||
    !trimmed.startsWith('/') ||
    trimmed.startsWith('//') ||
    trimmed.startsWith('/\\') ||
    trimmed.includes('://') ||
    trimmed.startsWith('/login')
  ) {
    return '/'
  }
  return trimmed
}

export function getRoleDisplayLabel(role: UserRole): string {
  if (role === 'admin') return 'Administrator'
  if (role === 'operator') return 'Operator'
  return 'Viewer'
}

export function getRoleBadgeTone(
  role: UserRole,
): 'emerald' | 'amber' | 'zinc' {
  if (role === 'admin') return 'emerald'
  if (role === 'operator') return 'amber'
  return 'zinc'
}
