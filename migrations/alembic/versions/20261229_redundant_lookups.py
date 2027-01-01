"""Retire the proven redundant PostgreSQL lookup indexes (#1221).

Revision ID: 20261229_redundant_lookups
Revises: 20261228_recording_history
"""

import logging
from typing import NamedTuple

from alembic import op
from sqlalchemy import Connection, text

revision = "20261229_redundant_lookups"
down_revision = "20261228_recording_history"
branch_labels = None
depends_on = None

logger = logging.getLogger("streamvault")
_RECEIPT_NAME = "sv_20261229_dropped_lookup_indexes"
_RECEIPT = f"public.{_RECEIPT_NAME}"
_RECEIPT_COMMENT = "StreamVault #1221: rollback receipt for 20261229_redundant_lookups"


class _Pair(NamedTuple):
    table: str
    column: str
    plain: str
    unique: str
    varchar_length: int | None = None  # None = integer; -1 = unbounded varchar


# Legacy DDL (001/002/003/014/019/030/037), not the ORM's index names alone.
_PAIRS = (
    _Pair("api_keys", "key_hash", "ix_api_keys_key_hash", "api_keys_key_hash_key", -1),
    _Pair(
        "notification_settings",
        "streamer_id",
        "idx_notification_settings_streamer_id",
        "notification_settings_streamer_id_key",
    ),
    _Pair(
        "notification_state",
        "user_id",
        "idx_notification_state_user_id",
        "notification_state_user_id_key",
    ),
    _Pair(
        "push_subscriptions",
        "endpoint",
        "ix_push_subscriptions_endpoint",
        "push_subscriptions_endpoint_key",
        2048,
    ),
    _Pair("sessions", "token", "idx_sessions_token", "sessions_token_key", 255),
    _Pair(
        "share_tokens", "token", "idx_share_tokens_token", "share_tokens_token_key", 255
    ),
    _Pair(
        "stream_metadata",
        "stream_id",
        "idx_stream_metadata_stream_id",
        "stream_metadata_stream_id_key",
    ),
    _Pair(
        "streamer_recording_settings",
        "streamer_id",
        "idx_streamer_recording_settings_streamer_id",
        "streamer_recording_settings_streamer_id_key",
    ),
    _Pair(
        "streamers",
        "twitch_id",
        "idx_streamers_twitch_id",
        "streamers_twitch_id_key",
        255,
    ),
)


class _Identity(NamedTuple):
    table_oid: int
    index_oid: int
    filenode: int


class _Scope(NamedTuple):
    ledger_oid: int
    owner_oid: int
    namespace_oid: int
    schema: str
    receipt_oid: int | None
    legacy_oid: int


def _scope(bind: Connection) -> _Scope:
    # env.py uses Alembic's unqualified version table. Do not infer the
    # project's namespace from the first search_path entry or from a DDL name.
    # A missing receipt beside the active ledger is not proof of a no-op:
    # the ledger can move independently, leaving the receipt out of sight.
    row = bind.execute(
        text("""
        SELECT v.oid, v.relowner, n.oid, n.nspname, r.oid, legacy.oid,
               r.relkind = 'r' AND r.relpersistence = 'p' AND r.relowner = v.relowner
               AND NOT r.relispartition AND NOT r.relrowsecurity
               AND pg_catalog.obj_description(r.oid, 'pg_class') = :receipt_comment
               AND NOT EXISTS (
                   SELECT FROM pg_catalog.pg_inherits h WHERE r.oid IN (h.inhrelid, h.inhparent)
               )
               AND ARRAY(
                   SELECT a.attname::text FROM pg_catalog.pg_attribute a
                   WHERE a.attrelid = r.oid AND a.attnum > 0 AND NOT a.attisdropped
               ) = ARRAY['dropped_indexes']
               AND EXISTS (
                   SELECT FROM pg_catalog.pg_attribute a
                   WHERE a.attrelid = r.oid AND a.attname = 'dropped_indexes'
                     AND a.atttypid = 'pg_catalog.text[]'::regtype AND a.attnotnull
               ) AS receipt_matches,
               EXISTS (
                   SELECT FROM pg_catalog.pg_class other_receipt
                   WHERE other_receipt.relname = :receipt
                     AND other_receipt.relnamespace <> n.oid
               )
        FROM pg_catalog.pg_class v
        JOIN pg_catalog.pg_namespace n ON n.oid = v.relnamespace
        LEFT JOIN pg_catalog.pg_class r ON r.relnamespace = n.oid AND r.relname = :receipt
        LEFT JOIN pg_catalog.pg_class legacy ON legacy.oid = pg_catalog.to_regclass('migrations')
            AND legacy.relnamespace = n.oid AND legacy.relkind = 'r' AND legacy.relpersistence = 'p'
            AND legacy.relowner = v.relowner AND NOT legacy.relispartition AND NOT legacy.relrowsecurity
            AND NOT EXISTS (
                SELECT FROM pg_catalog.pg_inherits h WHERE legacy.oid IN (h.inhrelid, h.inhparent)
            )
            AND ARRAY(
                SELECT a.attname || ':' || pg_catalog.format_type(a.atttypid, a.atttypmod)
                FROM pg_catalog.pg_attribute a
                WHERE a.attrelid = legacy.oid AND a.attnum > 0 AND NOT a.attisdropped
                ORDER BY a.attname
            ) = ARRAY['applied_at:timestamp with time zone', 'id:integer',
                      'script_name:character varying(255)', 'success:boolean']
        WHERE v.oid = pg_catalog.to_regclass('alembic_version')
          AND v.relkind = 'r' AND v.relpersistence = 'p'
    """),
        {"receipt": _RECEIPT_NAME, "receipt_comment": _RECEIPT_COMMENT},
    ).one_or_none()
    if row is None:
        raise RuntimeError(
            "Lookup-index migration scope is ambiguous: no persistent Alembic ledger"
        )
    (
        ledger_oid,
        owner_oid,
        namespace_oid,
        schema,
        receipt_oid,
        legacy_oid,
        receipt_matches,
        receipt_elsewhere,
    ) = row
    if receipt_elsewhere:
        raise RuntimeError(
            "Lookup-index migration scope is ambiguous: receipt outside the active ledger schema"
        )
    if legacy_oid is None:
        raise RuntimeError(
            "Lookup-index migration scope is ambiguous: legacy history and Alembic ledger disagree "
            "on schema, ownership, or table structure"
        )
    if receipt_oid is not None and receipt_matches is not True:
        raise RuntimeError("Lookup-index rollback receipt identity is unverified")
    return _Scope(ledger_oid, owner_oid, namespace_oid, schema, receipt_oid, legacy_oid)


def _require_scope(bind: Connection, scope: _Scope) -> None:
    if _scope(bind) != scope:
        raise RuntimeError("Lookup-index ledger or receipt namespace changed")


def _lock_ledgers(bind: Connection, scope: _Scope) -> None:
    schema = bind.dialect.identifier_preparer.quote_schema(scope.schema)
    bind.exec_driver_sql(
        f"LOCK TABLE ONLY {schema}.alembic_version, ONLY {schema}.migrations "
        "IN SHARE ROW EXCLUSIVE MODE"
    )
    _require_scope(bind, scope)
    if not bind.exec_driver_sql(f"""
        SELECT count(DISTINCT script_name) >= 48
               AND bool_or(script_name = '041_encrypt_proxy_credentials_after_schema.py')
        FROM ONLY {schema}.migrations WHERE success IS TRUE
    """).scalar_one():
        raise RuntimeError(
            "Lookup-index migration scope is ambiguous: legacy history is incomplete"
        )


_MATCH = text("""
    SELECT t.oid, i.oid, i.relfilenode
    FROM pg_catalog.pg_namespace n
    JOIN pg_catalog.pg_class t ON t.relnamespace = n.oid
    JOIN pg_catalog.pg_index x ON x.indrelid = t.oid
    JOIN pg_catalog.pg_class i ON i.oid = x.indexrelid AND i.relnamespace = n.oid
    JOIN pg_catalog.pg_am m ON m.oid = i.relam
    JOIN pg_catalog.pg_attribute a ON a.attrelid = t.oid AND a.attnum = x.indkey[0]
    JOIN pg_catalog.pg_attribute ia ON ia.attrelid = i.oid AND ia.attnum = 1
    JOIN pg_catalog.pg_opclass oc ON oc.oid = x.indclass[0] AND oc.opcmethod = m.oid
    WHERE n.oid = :namespace_oid AND n.nspname = 'public'
      AND t.relname = :table AND i.relname = :index AND pg_catalog.pg_table_is_visible(t.oid)
      AND t.relkind = 'r' AND t.relpersistence = 'p' AND NOT t.relispartition
      AND t.relreplident = 'd'
      AND NOT EXISTS (SELECT FROM pg_catalog.pg_inherits h WHERE t.oid IN (h.inhrelid, h.inhparent))
      AND NOT EXISTS (
        SELECT FROM pg_catalog.pg_depend d WHERE d.classid = 'pg_catalog.pg_class'::regclass
          AND d.objid = t.oid AND d.deptype IN ('e', 'x')
      )
      AND i.relkind = 'i' AND i.relpersistence = 'p' AND NOT i.relispartition
      AND i.relowner = t.relowner AND i.reloptions IS NULL AND i.reltablespace = 0
      AND i.relacl IS NULL AND ia.attoptions IS NULL
      AND m.amname = 'btree' AND x.indnatts = 1 AND x.indnkeyatts = 1
      AND x.indexprs IS NULL AND x.indpred IS NULL AND x.indoption[0] = 0
      AND a.attname = :column AND a.attnum > 0 AND a.attnotnull AND NOT a.attisdropped
      AND a.atttypid = pg_catalog.to_regtype(:type) AND a.atttypmod = :typmod
      AND x.indcollation[0] = a.attcollation
      AND a.attcollation = CASE WHEN :collatable THEN 'pg_catalog.default'::regcollation::oid ELSE 0::oid END
      AND oc.opcname = :opclass AND oc.opcdefault
      AND oc.opcnamespace = 'pg_catalog'::regnamespace
      AND x.indisvalid AND x.indisready AND x.indislive AND NOT x.indcheckxmin
      AND x.indisunique = :is_unique AND x.indimmediate
      AND NOT (x.indisprimary OR x.indisexclusion OR x.indisreplident OR x.indisclustered
               OR COALESCE((pg_catalog.to_jsonb(x)->>'indnullsnotdistinct')::boolean, false))
      AND CASE WHEN :is_unique THEN EXISTS (
        SELECT FROM pg_catalog.pg_constraint c
        WHERE c.conindid = i.oid AND c.conrelid = t.oid AND c.connamespace = n.oid
          AND c.conname = :index AND c.contype = 'u' AND c.conkey = ARRAY[a.attnum]
          AND c.convalidated AND NOT c.condeferrable AND c.conparentid = 0
      ) ELSE (
        NOT EXISTS (SELECT FROM pg_catalog.pg_constraint c WHERE c.conindid = i.oid)
        AND NOT EXISTS (
          SELECT FROM pg_catalog.pg_depend d WHERE d.refclassid = 'pg_catalog.pg_class'::regclass
            AND d.refobjid = i.oid
        )
        AND (SELECT count(*) FROM pg_catalog.pg_depend d
             WHERE d.classid = 'pg_catalog.pg_class'::regclass AND d.objid = i.oid) = 1
        AND EXISTS (
          SELECT FROM pg_catalog.pg_depend d WHERE d.classid = 'pg_catalog.pg_class'::regclass
            AND d.objid = i.oid AND d.objsubid = 0 AND d.deptype = 'a'
            AND d.refclassid = 'pg_catalog.pg_class'::regclass
            AND d.refobjid = t.oid AND d.refobjsubid = a.attnum
        )
        AND NOT EXISTS (
          SELECT FROM pg_catalog.pg_shdepend d WHERE d.classid = 'pg_catalog.pg_class'::regclass
            AND d.objid = i.oid AND d.dbid = (SELECT oid FROM pg_catalog.pg_database WHERE datname = current_database())
        )
        AND NOT EXISTS (
          SELECT FROM pg_catalog.pg_seclabel s WHERE s.classoid = 'pg_catalog.pg_class'::regclass AND s.objoid = i.oid
        )
        AND pg_catalog.obj_description(i.oid, 'pg_class') IS NULL
      ) END
""")


def _match(
    bind: Connection, scope: _Scope, pair: _Pair, *, unique: bool = False
) -> _Identity | None:
    length = pair.varchar_length
    row = bind.execute(
        _MATCH,
        dict(
            namespace_oid=scope.namespace_oid,
            table=pair.table,
            column=pair.column,
            index=pair.unique if unique else pair.plain,
            type="pg_catalog.int4" if length is None else "pg_catalog.varchar",
            typmod=length + 4 if length is not None and length > 0 else -1,
            opclass="int4_ops" if length is None else "text_ops",
            collatable=length is not None,
            is_unique=unique,
        ),
    ).one_or_none()
    return _Identity(*row) if row is not None else None


def _configure(bind: Connection) -> None:
    # Catalog rechecks must see DDL that committed while acquiring a lock.
    if (
        bind.exec_driver_sql("SHOW transaction_isolation").scalar_one()
        != "read committed"
    ):
        raise RuntimeError("Lookup-index migration requires READ COMMITTED isolation")
    if bind.exec_driver_sql("SHOW lock_timeout").scalar_one() == "0":
        bind.exec_driver_sql("SET LOCAL lock_timeout = '5s'")


def _holds_exclusive_lock(bind: Connection, oid: int) -> bool:
    return (
        bind.execute(
            text("""
        SELECT EXISTS (SELECT FROM pg_catalog.pg_locks
        WHERE pid = pg_catalog.pg_backend_pid() AND granted
          AND locktype = 'relation' AND mode = 'AccessExclusiveLock' AND relation = :oid)
    """),
            {"oid": oid},
        ).scalar_one()
        is True
    )


def _lock_table(bind: Connection, pair: _Pair, oid: int) -> None:
    bind.exec_driver_sql(
        f"LOCK TABLE ONLY public.{pair.table} IN ACCESS EXCLUSIVE MODE"
    )
    if not _holds_exclusive_lock(bind, oid):
        raise RuntimeError(f"Lookup-index table changed while locking: {pair.table}")


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return
    scope = _scope(bind)
    _configure(bind)
    _lock_ledgers(bind, scope)
    if scope.schema != "public":
        if scope.receipt_oid is not None:
            raise RuntimeError("Lookup-index rollback receipt is outside public")
        logger.info(
            "Retaining lookup indexes: both migration ledgers are outside public"
        )
        return
    if scope.receipt_oid is not None:
        raise RuntimeError("Lookup-index rollback receipt already exists")
    if not bind.execute(
        text("SELECT pg_catalog.pg_get_userbyid(:owner_oid) = current_user"),
        {"owner_oid": scope.owner_oid},
    ).scalar_one():
        raise RuntimeError(
            "Lookup-index upgrade must run as the migration ledger owner"
        )
    bind.exec_driver_sql(
        f"CREATE TABLE {_RECEIPT} (dropped_indexes pg_catalog.text[] NOT NULL)"
    )
    # Unlike a persisted OID, the table marker survives a logical dump/restore.
    bind.exec_driver_sql(f"COMMENT ON TABLE {_RECEIPT} IS '{_RECEIPT_COMMENT}'")
    created = _scope(bind)
    receipt_oid = created.receipt_oid
    if (
        created != scope._replace(receipt_oid=receipt_oid)
        or receipt_oid is None
        or not _holds_exclusive_lock(bind, receipt_oid)
    ):
        raise RuntimeError("Lookup-index receipt namespace changed during creation")
    scope = created
    default_space = bind.exec_driver_sql("""
        SELECT s.spcname FROM pg_catalog.pg_database d
        JOIN pg_catalog.pg_tablespace s ON s.oid = d.dattablespace
        WHERE d.datname = pg_catalog.current_database()
    """).scalar_one()
    dropped: list[str] = []
    for pair in _PAIRS:
        candidate = _match(bind, scope, pair)
        if candidate is None or default_space != "pg_default":
            logger.info(
                "Retaining public.%s: absent, shadowed, custom, or unverified definition",
                pair.plain,
            )
            continue
        counterpart = _match(bind, scope, pair, unique=True)
        if counterpart is None:
            logger.info(
                "Retaining public.%s: no verified UNIQUE counterpart", pair.plain
            )
            continue
        _lock_table(bind, pair, candidate.table_oid)
        if (
            _match(bind, scope, pair) != candidate
            or _match(bind, scope, pair, unique=True) != counterpart
        ):
            logger.info(
                "Retaining public.%s: catalog changed while acquiring table lock",
                pair.plain,
            )
            continue

        # PostgreSQL doesn't allow LOCK TABLE on an index. Setting the *existing*
        # tablespace is a no-op that takes AccessExclusiveLock on the index itself
        # (e.g. COMMENT/RENAME can otherwise race even with the heap locked).
        bind.exec_driver_sql(
            f"ALTER INDEX public.{pair.plain} SET TABLESPACE pg_default"
        )
        if (
            not _holds_exclusive_lock(bind, candidate.index_oid)
            or _match(bind, scope, pair) != candidate
        ):
            raise RuntimeError(
                f"Lookup index changed while acquiring index lock: {pair.plain}"
            )
        _require_scope(bind, scope)
        bind.exec_driver_sql(f"DROP INDEX public.{pair.plain} RESTRICT")
        if (
            bind.execute(
                text(
                    "SELECT EXISTS (SELECT FROM pg_catalog.pg_class WHERE oid = :oid)"
                ),
                {"oid": candidate.index_oid},
            ).scalar_one()
            or _match(bind, scope, pair, unique=True) != counterpart
        ):
            raise RuntimeError(
                f"Lookup index or namespace changed during drop: {pair.plain}"
            )
        dropped.append(pair.plain)
    if (
        bind.execute(
            text(
                f"INSERT INTO {_RECEIPT} VALUES (CAST(:names AS pg_catalog.text[])) RETURNING tableoid"
            ),
            {"names": dropped},
        ).scalar_one()
        != receipt_oid
    ):
        raise RuntimeError("Lookup-index receipt namespace changed during upgrade")
    _require_scope(bind, scope)


def downgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return
    scope = _scope(bind)
    _configure(bind)
    _lock_ledgers(bind, scope)
    if scope.schema != "public":
        if scope.receipt_oid is not None:
            raise RuntimeError("Lookup-index rollback receipt is outside public")
        return  # The upgrade was a no-op in this scope.
    receipt_oid = scope.receipt_oid
    if receipt_oid is None:
        raise RuntimeError("Lookup-index rollback receipt is missing in public")
    bind.exec_driver_sql(f"LOCK TABLE ONLY {_RECEIPT} IN ACCESS EXCLUSIVE MODE")
    if not _holds_exclusive_lock(bind, receipt_oid):
        raise RuntimeError("Lookup-index receipt namespace changed while locking")
    _require_scope(bind, scope)
    rows = bind.exec_driver_sql(
        f"SELECT tableoid, dropped_indexes FROM ONLY {_RECEIPT} LIMIT 2"
    ).all()
    if len(rows) != 1 or rows[0][0] != receipt_oid:
        raise RuntimeError("Invalid lookup-index rollback receipt")
    _, dropped = rows[0]
    if len(set(dropped)) != len(dropped) or set(dropped) - {
        pair.plain for pair in _PAIRS
    }:
        raise RuntimeError("Invalid lookup-index rollback receipt")
    for pair in _PAIRS:
        if pair.plain not in dropped:
            continue
        counterpart = _match(bind, scope, pair, unique=True)
        if counterpart is None:
            raise RuntimeError(
                f"Cannot restore {pair.plain}: UNIQUE counterpart has drifted"
            )
        _lock_table(bind, pair, counterpart.table_oid)
        if _match(bind, scope, pair, unique=True) != counterpart:
            raise RuntimeError(
                f"Cannot restore {pair.plain}: table or counterpart changed"
            )
        # No IF NOT EXISTS: a name reused after the upgrade must not be overwritten.
        _require_scope(bind, scope)
        bind.exec_driver_sql(
            f"CREATE INDEX {pair.plain} ON public.{pair.table} USING btree ({pair.column}) TABLESPACE pg_default"
        )
        restored = _match(bind, scope, pair)
        if restored is None or restored.table_oid != counterpart.table_oid:
            raise RuntimeError(f"Could not verify restored lookup index: {pair.plain}")
    _require_scope(bind, scope)
    bind.exec_driver_sql(f"DROP TABLE {_RECEIPT} RESTRICT")
    if bind.execute(
        text("SELECT EXISTS (SELECT FROM pg_catalog.pg_class WHERE oid = :oid)"),
        {"oid": receipt_oid},
    ).scalar_one():
        raise RuntimeError("Lookup-index receipt was replaced during downgrade")
    _require_scope(bind, scope._replace(receipt_oid=None))
