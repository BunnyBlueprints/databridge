"""PostgreSQL repositories for users, sessions, rate limits, and security audit events."""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, cast
from uuid import UUID, uuid4

from fastapi import status
from psycopg.types.json import Jsonb

from app.db.errors import DatabaseConflictError
from app.repositories.base import BaseRepository, escape_like_pattern, translate_db_error
from app.schemas.auth import (
    AuditActorType,
    AuditOutcome,
    AuthenticatedSessionInfo,
    SecurityAuditEventResponse,
    UserResponse,
    UserRole,
    UserStatus,
)
from app.schemas.connections import ConnectionApiError

# Dedicated PostgreSQL transaction advisory lock serializing role/status changes on admins.
LAST_ADMIN_ADVISORY_LOCK_KEY = 842_013_001

_USER_COLS = """
    id, email, normalized_email, display_name, password_hash, role, status,
    must_change_password, password_changed_at, last_login_at, disabled_at,
    created_at, updated_at
"""

_SESSION_COLS = """
    id, user_id, token_digest, created_at, last_activity_at,
    idle_expires_at, absolute_expires_at, revoked_at, revocation_reason, client_metadata
"""

_AUDIT_COLS = """
    id, actor_user_id, actor_email, actor_type, event_type,
    target_resource_type, target_resource_id, outcome, context, created_at
"""

_GET_USER_BY_ID_SQL = "SELECT __COLS__ FROM users WHERE id = %s".replace("__COLS__", _USER_COLS)
_GET_USER_BY_EMAIL_SQL = "SELECT __COLS__ FROM users WHERE normalized_email = %s".replace(
    "__COLS__", _USER_COLS
)
_SELECT_USER_FOR_UPDATE_SQL = "SELECT __COLS__ FROM users WHERE id = %s FOR UPDATE".replace(
    "__COLS__", _USER_COLS
)
_INSERT_USER_SQL = """
    INSERT INTO users (
        id, email, normalized_email, display_name, password_hash,
        role, status, must_change_password, password_changed_at,
        created_at, updated_at
    )
    VALUES (%s, %s, %s, %s, %s, %s, 'active', %s, %s, %s, %s)
    RETURNING __COLS__
""".replace("__COLS__", _USER_COLS)
_UPDATE_USER_SQL = """
    UPDATE users
    SET display_name = %s,
        role = %s,
        updated_at = %s
    WHERE id = %s
    RETURNING __COLS__
""".replace("__COLS__", _USER_COLS)
_DISABLE_USER_SQL = """
    UPDATE users
    SET status = 'disabled',
        disabled_at = %s,
        updated_at = %s
    WHERE id = %s
    RETURNING __COLS__
""".replace("__COLS__", _USER_COLS)
_ENABLE_USER_SQL = """
    UPDATE users
    SET status = 'active',
        disabled_at = NULL,
        updated_at = %s
    WHERE id = %s
    RETURNING __COLS__
""".replace("__COLS__", _USER_COLS)
_UPDATE_PASSWORD_SQL = """
    UPDATE users
    SET password_hash = %s,
        must_change_password = %s,
        password_changed_at = %s,
        updated_at = %s
    WHERE id = %s
    RETURNING __COLS__
""".replace("__COLS__", _USER_COLS)
_UPDATE_LOGIN_WITH_REHASH_SQL = """
    UPDATE users
    SET last_login_at = %s,
        password_hash = %s,
        updated_at = %s
    WHERE id = %s
    RETURNING __COLS__
""".replace("__COLS__", _USER_COLS)
_UPDATE_LOGIN_SQL = """
    UPDATE users
    SET last_login_at = %s,
        updated_at = %s
    WHERE id = %s
    RETURNING __COLS__
""".replace("__COLS__", _USER_COLS)
_INSERT_SESSION_SQL = """
    INSERT INTO auth_sessions (
        id, user_id, token_digest, created_at, last_activity_at,
        idle_expires_at, absolute_expires_at, client_metadata
    )
    VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
    RETURNING __COLS__
""".replace("__COLS__", _SESSION_COLS)
_REVOKE_SESSION_BY_DIGEST_SQL = """
    UPDATE auth_sessions
    SET revoked_at = %s,
        revocation_reason = %s
    WHERE token_digest = %s AND revoked_at IS NULL
    RETURNING __COLS__
""".replace("__COLS__", _SESSION_COLS)
_INSERT_AUDIT_SQL = """
    INSERT INTO security_audit_events (
        id, actor_user_id, actor_email, actor_type, event_type,
        target_resource_type, target_resource_id, outcome, context, created_at
    )
    VALUES (%s, %s::uuid, %s, %s, %s, %s, %s, %s, %s, %s)
    RETURNING __COLS__
""".replace("__COLS__", _AUDIT_COLS)


def _as_utc(value: Any) -> datetime:
    if isinstance(value, datetime):
        return value if value.tzinfo is not None else value.replace(tzinfo=UTC)
    return datetime.fromisoformat(str(value))


@dataclass(frozen=True)
class UserRecord:
    """Internal user persistence record (password_hash never leaves backend auth)."""

    id: UUID
    email: str
    normalized_email: str
    display_name: str
    password_hash: str
    role: UserRole
    status: UserStatus
    must_change_password: bool
    password_changed_at: datetime | None
    last_login_at: datetime | None
    disabled_at: datetime | None
    created_at: datetime
    updated_at: datetime

    def to_response(self) -> UserResponse:
        return UserResponse(
            id=self.id,
            email=self.email,
            displayName=self.display_name,
            role=self.role,
            status=self.status,
            mustChangePassword=self.must_change_password,
            passwordChangedAt=self.password_changed_at,
            lastLoginAt=self.last_login_at,
            disabledAt=self.disabled_at,
            createdAt=self.created_at,
            updatedAt=self.updated_at,
        )


@dataclass(frozen=True)
class SessionRecord:
    """Internal auth session persistence record."""

    id: UUID
    user_id: UUID
    token_digest: str
    created_at: datetime
    last_activity_at: datetime
    idle_expires_at: datetime
    absolute_expires_at: datetime
    revoked_at: datetime | None
    revocation_reason: str | None
    client_metadata: dict[str, Any]

    def to_info(self) -> AuthenticatedSessionInfo:
        return AuthenticatedSessionInfo(
            id=self.id,
            createdAt=self.created_at,
            lastActivityAt=self.last_activity_at,
            idleExpiresAt=self.idle_expires_at,
            absoluteExpiresAt=self.absolute_expires_at,
        )


def _row_to_user(row: tuple[Any, ...]) -> UserRecord:
    return UserRecord(
        id=UUID(str(row[0])),
        email=str(row[1]),
        normalized_email=str(row[2]),
        display_name=str(row[3]),
        password_hash=str(row[4]),
        role=cast(UserRole, str(row[5])),
        status=cast(UserStatus, str(row[6])),
        must_change_password=bool(row[7]),
        password_changed_at=_as_utc(row[8]) if row[8] is not None else None,
        last_login_at=_as_utc(row[9]) if row[9] is not None else None,
        disabled_at=_as_utc(row[10]) if row[10] is not None else None,
        created_at=_as_utc(row[11]),
        updated_at=_as_utc(row[12]),
    )


def _row_to_session(row: tuple[Any, ...]) -> SessionRecord:
    raw_meta = row[9] if len(row) > 9 and isinstance(row[9], dict) else {}
    return SessionRecord(
        id=UUID(str(row[0])),
        user_id=UUID(str(row[1])),
        token_digest=str(row[2]),
        created_at=_as_utc(row[3]),
        last_activity_at=_as_utc(row[4]),
        idle_expires_at=_as_utc(row[5]),
        absolute_expires_at=_as_utc(row[6]),
        revoked_at=_as_utc(row[7]) if row[7] is not None else None,
        revocation_reason=str(row[8]) if row[8] is not None else None,
        client_metadata=dict(raw_meta),
    )


def _row_to_audit_event(row: tuple[Any, ...]) -> SecurityAuditEventResponse:
    raw_ctx = row[8] if isinstance(row[8], dict) else {}
    return SecurityAuditEventResponse(
        id=UUID(str(row[0])),
        actorUserId=UUID(str(row[1])) if row[1] is not None else None,
        actorEmail=str(row[2]) if row[2] is not None else None,
        actorType=cast(AuditActorType, str(row[3])),
        eventType=str(row[4]),
        targetResourceType=str(row[5]) if row[5] is not None else None,
        targetResourceId=str(row[6]) if row[6] is not None else None,
        outcome=cast(AuditOutcome, str(row[7])),
        context=dict(raw_ctx),
        createdAt=_as_utc(row[9]),
    )


class AuthRepository(BaseRepository):
    """Repository managing users, sessions, and PostgreSQL login rate limits."""

    async def has_active_admin(self, *, conn: Any | None = None) -> bool:
        sql_text = "SELECT EXISTS (SELECT 1 FROM users WHERE role = 'admin' AND status = 'active')"
        if conn is not None:
            cur = await conn.execute(sql_text)
            row = await cur.fetchone()
            return bool(row and row[0])
        async with self.connection() as db_conn:
            cur = await db_conn.execute(sql_text)
            row = await cur.fetchone()
            return bool(row and row[0])

    async def get_user_by_id(self, user_id: str, *, conn: Any | None = None) -> UserRecord | None:
        if conn is not None:
            cur = await conn.execute(_GET_USER_BY_ID_SQL, (user_id,))
            row = await cur.fetchone()
            return _row_to_user(row) if row is not None else None
        async with self.connection() as db_conn:
            cur = await db_conn.execute(_GET_USER_BY_ID_SQL, (user_id,))
            row = await cur.fetchone()
            return _row_to_user(row) if row is not None else None

    async def get_user_by_normalized_email(
        self, normalized_email: str, *, conn: Any | None = None
    ) -> UserRecord | None:
        if conn is not None:
            cur = await conn.execute(_GET_USER_BY_EMAIL_SQL, (normalized_email,))
            row = await cur.fetchone()
            return _row_to_user(row) if row is not None else None
        async with self.connection() as db_conn:
            cur = await db_conn.execute(_GET_USER_BY_EMAIL_SQL, (normalized_email,))
            row = await cur.fetchone()
            return _row_to_user(row) if row is not None else None

    async def list_users(
        self,
        *,
        search_query: str | None = None,
        role: UserRole | None = None,
        status_filter: UserStatus | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[list[UserRecord], int]:
        escaped = (
            f"%{escape_like_pattern(search_query.strip().lower())}%"
            if search_query and search_query.strip()
            else None
        )
        where_sql = """
            (%s::text IS NULL OR role = %s)
            AND (%s::text IS NULL OR status = %s)
            AND (
                %s::text IS NULL
                OR normalized_email LIKE %s ESCAPE '\\'
                OR lower(display_name) LIKE %s ESCAPE '\\'
            )
        """
        count_sql = "SELECT COUNT(*) FROM users WHERE __WHERE__".replace("__WHERE__", where_sql)
        list_sql = (
            (
                "SELECT __COLS__ FROM users WHERE __WHERE__ "
                "ORDER BY created_at DESC, id DESC LIMIT %s OFFSET %s"
            )
            .replace("__COLS__", _USER_COLS)
            .replace("__WHERE__", where_sql)
        )
        filter_params = (role, role, status_filter, status_filter, escaped, escaped, escaped)

        async with self.connection() as conn:
            count_cur = await conn.execute(count_sql, filter_params)
            count_row = await count_cur.fetchone()
            total = int(count_row[0]) if count_row else 0

            list_cur = await conn.execute(list_sql, (*filter_params, limit, offset))
            rows = await list_cur.fetchall()
            return [_row_to_user(r) for r in rows], total

    async def create_user(
        self,
        *,
        email: str,
        normalized_email: str,
        display_name: str,
        password_hash: str,
        role: UserRole,
        must_change_password: bool,
        now: datetime,
        conn: Any | None = None,
    ) -> UserRecord:
        user_id = str(uuid4())
        params = (
            user_id,
            email,
            normalized_email,
            display_name,
            password_hash,
            role,
            must_change_password,
            now,
            now,
            now,
        )
        if conn is not None:
            try:
                cur = await conn.execute(_INSERT_USER_SQL, params)
                row = await cur.fetchone()
                if row is None:
                    raise DatabaseConflictError("Unable to create user record.")
                return _row_to_user(row)
            except Exception as exc:
                raise translate_db_error(exc) from exc

        async with self.transaction() as tx_conn:
            cur = await tx_conn.execute(_INSERT_USER_SQL, params)
            row = await cur.fetchone()
            if row is None:
                raise DatabaseConflictError("Unable to create user record.")
            return _row_to_user(row)

    async def _lock_and_check_last_admin(
        self, conn: Any, target_user_id: str, *, action_label: str
    ) -> UserRecord:
        await conn.execute("SELECT pg_advisory_xact_lock(%s)", (LAST_ADMIN_ADVISORY_LOCK_KEY,))
        await conn.execute(
            "SELECT id FROM users WHERE role = 'admin' AND status = 'active' ORDER BY id FOR UPDATE"
        )
        cur = await conn.execute(_SELECT_USER_FOR_UPDATE_SQL, (target_user_id,))
        row = await cur.fetchone()
        if row is None:
            raise ConnectionApiError(
                error_code="USER_NOT_FOUND",
                message="User account not found.",
                http_status=status.HTTP_404_NOT_FOUND,
            )
        target = _row_to_user(row)
        if target.role == "admin" and target.status == "active":
            count_cur = await conn.execute(
                (
                    "SELECT COUNT(*) FROM users "
                    "WHERE role = 'admin' AND status = 'active' AND id <> %s"
                ),
                (target_user_id,),
            )
            count_row = await count_cur.fetchone()
            remaining = int(count_row[0]) if count_row else 0
            if remaining < 1:
                raise DatabaseConflictError(
                    f"Cannot {action_label} the last active administrator.",
                    error_code="LAST_ADMIN_PROTECTED",
                )
        return target

    async def update_user(
        self,
        user_id: str,
        *,
        display_name: str | None,
        role: UserRole | None,
        now: datetime,
        conn: Any | None = None,
    ) -> tuple[UserRecord, UserRecord, int]:
        async def _execute(tx_conn: Any) -> tuple[UserRecord, UserRecord, int]:
            if role is not None and role != "admin":
                before = await self._lock_and_check_last_admin(
                    tx_conn, user_id, action_label="demote"
                )
            else:
                cur = await tx_conn.execute(_SELECT_USER_FOR_UPDATE_SQL, (user_id,))
                row = await cur.fetchone()
                if row is None:
                    raise ConnectionApiError(
                        error_code="USER_NOT_FOUND",
                        message="User account not found.",
                        http_status=status.HTTP_404_NOT_FOUND,
                    )
                before = _row_to_user(row)

            new_display = display_name if display_name is not None else before.display_name
            new_role = role if role is not None else before.role
            role_changed = new_role != before.role

            upd_cur = await tx_conn.execute(
                _UPDATE_USER_SQL,
                (new_display, new_role, now, user_id),
            )
            upd_row = await upd_cur.fetchone()
            if upd_row is None:
                raise ConnectionApiError(
                    error_code="USER_NOT_FOUND",
                    message="User account not found.",
                    http_status=status.HTTP_404_NOT_FOUND,
                )
            after = _row_to_user(upd_row)

            revoked_count = 0
            if role_changed:
                revoked_count = await self.revoke_user_sessions(
                    user_id, now=now, reason="role_changed", conn=tx_conn
                )
            return before, after, revoked_count

        if conn is not None:
            return await _execute(conn)
        async with self.transaction() as tx_conn:
            return await _execute(tx_conn)

    async def disable_user(
        self, user_id: str, *, now: datetime, conn: Any | None = None
    ) -> tuple[UserRecord, int]:
        async def _execute(tx_conn: Any) -> tuple[UserRecord, int]:
            target = await self._lock_and_check_last_admin(tx_conn, user_id, action_label="disable")
            if target.status == "disabled":
                revoked = await self.revoke_user_sessions(
                    user_id, now=now, reason="user_disabled", conn=tx_conn
                )
                return target, revoked

            upd_cur = await tx_conn.execute(_DISABLE_USER_SQL, (now, now, user_id))
            upd_row = await upd_cur.fetchone()
            if upd_row is None:
                raise ConnectionApiError(
                    error_code="USER_NOT_FOUND",
                    message="User account not found.",
                    http_status=status.HTTP_404_NOT_FOUND,
                )
            revoked = await self.revoke_user_sessions(
                user_id, now=now, reason="user_disabled", conn=tx_conn
            )
            return _row_to_user(upd_row), revoked

        if conn is not None:
            return await _execute(conn)
        async with self.transaction() as tx_conn:
            return await _execute(tx_conn)

    async def enable_user(
        self, user_id: str, *, now: datetime, conn: Any | None = None
    ) -> UserRecord:
        async def _execute(tx_conn: Any) -> UserRecord:
            upd_cur = await tx_conn.execute(_ENABLE_USER_SQL, (now, user_id))
            upd_row = await upd_cur.fetchone()
            if upd_row is None:
                raise ConnectionApiError(
                    error_code="USER_NOT_FOUND",
                    message="User account not found.",
                    http_status=status.HTTP_404_NOT_FOUND,
                )
            return _row_to_user(upd_row)

        if conn is not None:
            return await _execute(conn)
        async with self.transaction() as tx_conn:
            return await _execute(tx_conn)

    async def update_password(
        self,
        user_id: str,
        *,
        password_hash: str,
        must_change_password: bool,
        now: datetime,
        reason: str,
        keep_session_id: str | None = None,
        conn: Any | None = None,
    ) -> tuple[UserRecord, int]:
        async def _execute(tx_conn: Any) -> tuple[UserRecord, int]:
            cur = await tx_conn.execute(
                _UPDATE_PASSWORD_SQL,
                (password_hash, must_change_password, now, now, user_id),
            )
            row = await cur.fetchone()
            if row is None:
                raise ConnectionApiError(
                    error_code="USER_NOT_FOUND",
                    message="User account not found.",
                    http_status=status.HTTP_404_NOT_FOUND,
                )
            if keep_session_id is not None:
                rev_cur = await tx_conn.execute(
                    """
                    UPDATE auth_sessions
                    SET revoked_at = %s,
                        revocation_reason = %s
                    WHERE user_id = %s AND revoked_at IS NULL AND id <> %s
                    RETURNING id
                    """,
                    (now, reason, user_id, keep_session_id),
                )
            else:
                rev_cur = await tx_conn.execute(
                    """
                    UPDATE auth_sessions
                    SET revoked_at = %s,
                        revocation_reason = %s
                    WHERE user_id = %s AND revoked_at IS NULL
                    RETURNING id
                    """,
                    (now, reason, user_id),
                )
            revoked_rows = await rev_cur.fetchall()
            return _row_to_user(row), len(revoked_rows)

        if conn is not None:
            return await _execute(conn)
        async with self.transaction() as tx_conn:
            return await _execute(tx_conn)

    async def record_successful_login(
        self,
        user_id: str,
        *,
        new_password_hash: str | None,
        token_digest: str,
        idle_expires_at: datetime,
        absolute_expires_at: datetime,
        client_metadata: dict[str, Any],
        rotate_from_digest: str | None,
        now: datetime,
        conn: Any | None = None,
    ) -> tuple[UserRecord, SessionRecord]:
        async def _execute(tx_conn: Any) -> tuple[UserRecord, SessionRecord]:
            if rotate_from_digest:
                await tx_conn.execute(
                    """
                    UPDATE auth_sessions
                    SET revoked_at = %s,
                        revocation_reason = 'login_rotation'
                    WHERE token_digest = %s AND revoked_at IS NULL
                    """,
                    (now, rotate_from_digest),
                )

            if new_password_hash is not None:
                user_cur = await tx_conn.execute(
                    _UPDATE_LOGIN_WITH_REHASH_SQL,
                    (now, new_password_hash, now, user_id),
                )
            else:
                user_cur = await tx_conn.execute(
                    _UPDATE_LOGIN_SQL,
                    (now, now, user_id),
                )
            user_row = await user_cur.fetchone()
            if user_row is None:
                raise ConnectionApiError(
                    error_code="USER_NOT_FOUND",
                    message="User account not found.",
                    http_status=status.HTTP_404_NOT_FOUND,
                )

            session_id = str(uuid4())
            sess_cur = await tx_conn.execute(
                _INSERT_SESSION_SQL,
                (
                    session_id,
                    user_id,
                    token_digest,
                    now,
                    now,
                    idle_expires_at,
                    absolute_expires_at,
                    Jsonb(client_metadata),
                ),
            )
            sess_row = await sess_cur.fetchone()
            if sess_row is None:
                raise DatabaseConflictError("Failed to persist authentication session.")
            return _row_to_user(user_row), _row_to_session(sess_row)

        if conn is not None:
            return await _execute(conn)
        async with self.transaction() as tx_conn:
            return await _execute(tx_conn)

    async def get_session_and_user_by_digest(
        self, token_digest: str
    ) -> tuple[SessionRecord, UserRecord] | None:
        sql_text = """
            SELECT
                s.id, s.user_id, s.token_digest, s.created_at, s.last_activity_at,
                s.idle_expires_at, s.absolute_expires_at, s.revoked_at, s.revocation_reason,
                s.client_metadata,
                u.id, u.email, u.normalized_email, u.display_name, u.password_hash,
                u.role, u.status, u.must_change_password, u.password_changed_at,
                u.last_login_at, u.disabled_at, u.created_at, u.updated_at
            FROM auth_sessions s
            JOIN users u ON u.id = s.user_id
            WHERE s.token_digest = %s
        """
        async with self.connection() as conn:
            cur = await conn.execute(sql_text, (token_digest,))
            row = await cur.fetchone()
            if row is None:
                return None
            return _row_to_session(row[:10]), _row_to_user(row[10:])

    async def touch_session(
        self,
        session_id: str,
        *,
        now: datetime,
        new_idle_expires_at: datetime,
    ) -> None:
        async with self.transaction() as conn:
            await conn.execute(
                """
                UPDATE auth_sessions
                SET last_activity_at = %s,
                    idle_expires_at = LEAST(absolute_expires_at, %s)
                WHERE id = %s AND revoked_at IS NULL
                """,
                (now, new_idle_expires_at, session_id),
            )

    async def rotate_session_token(
        self,
        old_session_id: str,
        *,
        user_id: str,
        new_token_digest: str,
        idle_expires_at: datetime,
        absolute_expires_at: datetime,
        client_metadata: dict[str, Any],
        now: datetime,
        conn: Any | None = None,
    ) -> SessionRecord:
        async def _execute(tx_conn: Any) -> SessionRecord:
            await tx_conn.execute(
                """
                UPDATE auth_sessions
                SET revoked_at = %s,
                    revocation_reason = 'token_rotated'
                WHERE id = %s AND revoked_at IS NULL
                """,
                (now, old_session_id),
            )
            new_id = str(uuid4())
            cur = await tx_conn.execute(
                _INSERT_SESSION_SQL,
                (
                    new_id,
                    user_id,
                    new_token_digest,
                    now,
                    now,
                    idle_expires_at,
                    absolute_expires_at,
                    Jsonb(client_metadata),
                ),
            )
            row = await cur.fetchone()
            if row is None:
                raise DatabaseConflictError("Failed to rotate authentication session.")
            return _row_to_session(row)

        if conn is not None:
            return await _execute(conn)
        async with self.transaction() as tx_conn:
            return await _execute(tx_conn)

    async def revoke_session_by_digest(
        self,
        token_digest: str,
        *,
        now: datetime,
        reason: str,
        conn: Any | None = None,
    ) -> SessionRecord | None:
        if conn is not None:
            cur = await conn.execute(_REVOKE_SESSION_BY_DIGEST_SQL, (now, reason, token_digest))
            row = await cur.fetchone()
            return _row_to_session(row) if row is not None else None
        async with self.transaction() as tx_conn:
            cur = await tx_conn.execute(_REVOKE_SESSION_BY_DIGEST_SQL, (now, reason, token_digest))
            row = await cur.fetchone()
            return _row_to_session(row) if row is not None else None

    async def revoke_user_sessions(
        self,
        user_id: str,
        *,
        now: datetime,
        reason: str,
        conn: Any | None = None,
    ) -> int:
        sql_text = """
            UPDATE auth_sessions
            SET revoked_at = %s,
                revocation_reason = %s
            WHERE user_id = %s AND revoked_at IS NULL
            RETURNING id
        """
        if conn is not None:
            cur = await conn.execute(sql_text, (now, reason, user_id))
            rows = await cur.fetchall()
            return len(rows)
        async with self.transaction() as tx_conn:
            cur = await tx_conn.execute(sql_text, (now, reason, user_id))
            rows = await cur.fetchall()
            return len(rows)

    async def cleanup_expired_sessions(self, *, batch_limit: int, now: datetime) -> int:
        """Delete bounded batch of already-expired or long-revoked sessions."""
        revoked_cutoff = now - timedelta(hours=24)
        async with self.transaction() as conn:
            cur = await conn.execute(
                """
                WITH target AS (
                    SELECT id
                    FROM auth_sessions
                    WHERE absolute_expires_at <= %s
                       OR idle_expires_at <= %s
                       OR (revoked_at IS NOT NULL AND revoked_at <= %s)
                    LIMIT %s
                )
                DELETE FROM auth_sessions s
                USING target
                WHERE s.id = target.id
                RETURNING s.id
                """,
                (now, now, revoked_cutoff, batch_limit),
            )
            rows = await cur.fetchall()
            return len(rows)

    async def is_login_rate_limited(self, bucket_key: str, *, now: datetime) -> bool:
        async with self.connection() as conn:
            cur = await conn.execute(
                """
                SELECT blocked_until
                FROM auth_login_rate_limits
                WHERE bucket_key = %s
                """,
                (bucket_key,),
            )
            row = await cur.fetchone()
            if row is None or row[0] is None:
                return False
            return _as_utc(row[0]) > now

    async def record_login_failure(
        self,
        bucket_key: str,
        *,
        now: datetime,
        window_seconds: int,
        max_attempts: int,
        lockout_seconds: int,
    ) -> tuple[bool, bool]:
        """Atomically record a failed login attempt in PostgreSQL.

        Returns `(is_blocked_now, should_suppress_audit)`.
        """
        window_cutoff = now - timedelta(seconds=window_seconds)
        lockout_until = now + timedelta(seconds=lockout_seconds)

        async with self.transaction() as conn:
            cur = await conn.execute(
                """
                SELECT window_started_at, attempt_count, blocked_until, audit_suppressed_count
                FROM auth_login_rate_limits
                WHERE bucket_key = %s
                FOR UPDATE
                """,
                (bucket_key,),
            )
            row = await cur.fetchone()
            if row is None:
                is_blocked = max_attempts <= 1
                await conn.execute(
                    """
                    INSERT INTO auth_login_rate_limits (
                        bucket_key, window_started_at, attempt_count, blocked_until,
                        audit_suppressed_count, updated_at
                    )
                    VALUES (%s, %s, 1, %s, 0, %s)
                    """,
                    (bucket_key, now, lockout_until if is_blocked else None, now),
                )
                return is_blocked, False

            window_started = _as_utc(row[0])
            attempt_count = int(row[1])
            blocked_until = _as_utc(row[2]) if row[2] is not None else None

            if blocked_until is not None and blocked_until > now:
                await conn.execute(
                    """
                    UPDATE auth_login_rate_limits
                    SET attempt_count = attempt_count + 1,
                        audit_suppressed_count = audit_suppressed_count + 1,
                        updated_at = %s
                    WHERE bucket_key = %s
                    """,
                    (now, bucket_key),
                )
                return True, True

            if window_started < window_cutoff or (
                blocked_until is not None and blocked_until <= now
            ):
                new_count = 1
                new_window = now
            else:
                new_count = attempt_count + 1
                new_window = window_started

            newly_blocked = new_count >= max_attempts
            new_blocked_until = lockout_until if newly_blocked else None
            await conn.execute(
                """
                UPDATE auth_login_rate_limits
                SET window_started_at = %s,
                    attempt_count = %s,
                    blocked_until = %s,
                    audit_suppressed_count = 0,
                    updated_at = %s
                WHERE bucket_key = %s
                """,
                (new_window, new_count, new_blocked_until, now, bucket_key),
            )
            return newly_blocked, False

    async def clear_login_rate_limit(self, bucket_key: str) -> None:
        async with self.transaction() as conn:
            await conn.execute(
                "DELETE FROM auth_login_rate_limits WHERE bucket_key = %s",
                (bucket_key,),
            )

    async def cleanup_stale_rate_limits(
        self, *, now: datetime, window_seconds: int, batch_limit: int = 200
    ) -> int:
        cutoff = now - timedelta(seconds=max(window_seconds, 3600))
        async with self.transaction() as conn:
            cur = await conn.execute(
                """
                WITH target AS (
                    SELECT bucket_key
                    FROM auth_login_rate_limits
                    WHERE updated_at < %s
                      AND (blocked_until IS NULL OR blocked_until < %s)
                    LIMIT %s
                )
                DELETE FROM auth_login_rate_limits r
                USING target
                WHERE r.bucket_key = target.bucket_key
                RETURNING r.bucket_key
                """,
                (cutoff, now, batch_limit),
            )
            rows = await cur.fetchall()
            return len(rows)


class SecurityAuditRepository(BaseRepository):
    """Repository persisting and querying durable security audit events."""

    async def insert_event(
        self,
        *,
        actor_user_id: str | None,
        actor_email: str | None,
        actor_type: AuditActorType,
        event_type: str,
        target_resource_type: str | None = None,
        target_resource_id: str | None = None,
        outcome: AuditOutcome = "success",
        context: dict[str, Any] | None = None,
        now: datetime | None = None,
        conn: Any | None = None,
    ) -> SecurityAuditEventResponse:
        event_id = str(uuid4())
        ts = now or datetime.now(UTC)
        params = (
            event_id,
            actor_user_id,
            actor_email,
            actor_type,
            event_type,
            target_resource_type,
            target_resource_id,
            outcome,
            Jsonb(context or {}),
            ts,
        )
        if conn is not None:
            cur = await conn.execute(_INSERT_AUDIT_SQL, params)
            row = await cur.fetchone()
            assert row is not None
            return _row_to_audit_event(row)

        async with self.transaction() as tx_conn:
            cur = await tx_conn.execute(_INSERT_AUDIT_SQL, params)
            row = await cur.fetchone()
            assert row is not None
            return _row_to_audit_event(row)

    async def list_events(
        self,
        *,
        event_type: str | None = None,
        actor_user_id: str | None = None,
        outcome: AuditOutcome | None = None,
        start_at: datetime | None = None,
        end_at: datetime | None = None,
        search_query: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[list[SecurityAuditEventResponse], int]:
        clean_event_type = event_type.strip() if event_type and event_type.strip() else None
        escaped = (
            f"%{escape_like_pattern(search_query.strip().lower())}%"
            if search_query and search_query.strip()
            else None
        )
        where_sql = """
            (%s::text IS NULL OR event_type = %s)
            AND (%s::uuid IS NULL OR actor_user_id = %s::uuid)
            AND (%s::text IS NULL OR outcome = %s)
            AND (%s::timestamptz IS NULL OR created_at >= %s)
            AND (%s::timestamptz IS NULL OR created_at <= %s)
            AND (
                %s::text IS NULL
                OR lower(COALESCE(actor_email, '')) LIKE %s ESCAPE '\\'
                OR lower(event_type) LIKE %s ESCAPE '\\'
                OR lower(COALESCE(target_resource_id, '')) LIKE %s ESCAPE '\\'
                OR lower(COALESCE(target_resource_type, '')) LIKE %s ESCAPE '\\'
            )
        """
        count_sql = "SELECT COUNT(*) FROM security_audit_events WHERE __WHERE__".replace(
            "__WHERE__", where_sql
        )
        list_sql = (
            (
                "SELECT __COLS__ FROM security_audit_events WHERE __WHERE__ "
                "ORDER BY created_at DESC, id DESC LIMIT %s OFFSET %s"
            )
            .replace("__COLS__", _AUDIT_COLS)
            .replace("__WHERE__", where_sql)
        )
        filter_params = (
            clean_event_type,
            clean_event_type,
            actor_user_id,
            actor_user_id,
            outcome,
            outcome,
            start_at,
            start_at,
            end_at,
            end_at,
            escaped,
            escaped,
            escaped,
            escaped,
            escaped,
        )

        async with self.connection() as conn:
            count_cur = await conn.execute(count_sql, filter_params)
            count_row = await count_cur.fetchone()
            total = int(count_row[0]) if count_row else 0

            list_cur = await conn.execute(list_sql, (*filter_params, limit, offset))
            rows = await list_cur.fetchall()
            return [_row_to_audit_event(r) for r in rows], total
