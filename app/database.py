import psycopg
from psycopg import errors as pg_errors
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Optional
import datetime
import logging
import threading
import time

from app.lag import build_period_order
from app.opening import OpeningValues, is_actual_version

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[
        logging.StreamHandler(),
        logging.FileHandler("logs/calculation.log")
    ]
)
logger = logging.getLogger(__name__)

# ── PostgreSQL naming ────────────────────────────────────────────────────────
# Tables and columns keep their SQL Server names (SheetData, MetricId, …).
# PostgreSQL folds unquoted names to lower case, so every name in the queries
# below is written in double quotes — including column aliases, because the
# returned dict keys ("MetricCode", "TimeBehavior", …) are read by name in
# calculator.py.


def utc_now() -> datetime.datetime:
    """Time-zone aware UTC now — the log columns are timestamptz, and a naive
    datetime would be read in the server's own time zone."""
    return datetime.datetime.now(datetime.timezone.utc)


# ── Amount values sent to the database ───────────────────────────────────────
# SheetData / staging Amount and TotalAmount are numeric(18,2): 2 decimals,
# at most 16 digits before the point. Values are rounded here (half up, the
# same as PostgreSQL's own rounding) so a ratio like 0.33333333333333331 or
# 1.2e-15 never fails the save, and a value too large for the column is
# logged and saved as NULL instead of failing the whole batch.
_AMOUNT_STEP = Decimal("0.01")
_AMOUNT_MAX = Decimal("1e16")  # numeric(18,2): 16 digits before the point


def to_sql_amount(value) -> Optional[Decimal]:
    """float/int/Decimal/None -> Decimal rounded to 2 decimals, or None.
    NaN / infinity / values too large for numeric(18,2) become None."""
    if value is None:
        return None
    try:
        d = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        return None
    if not d.is_finite():
        return None
    d = d.quantize(_AMOUNT_STEP, rounding=ROUND_HALF_UP)
    if abs(d) >= _AMOUNT_MAX:
        logger.warning(f"Amount {value} too large for numeric(18,2) — saved as NULL")
        return None
    return d


# ── Errors: retry or not ─────────────────────────────────────────────────────
# SQLSTATEs that mean "try again later": serialization failure, deadlock,
# too many connections, server shutting down / starting up, query cancelled
# (statement timeout). Class 08 (connection problems) is matched by prefix.
TRANSIENT_SQLSTATES = {"40001", "40P01", "53300", "57P01", "57P02", "57P03", "57014"}


def is_transient_db_error(error: BaseException) -> bool:
    """True if a retry could succeed (lost connection, timeout, deadlock).
    Walks the exception chain, since the helpers below wrap errors with
    `raise ... from e`."""
    current: BaseException | None = error
    while current is not None:
        if isinstance(current, (psycopg.OperationalError, psycopg.InterfaceError,
                                TimeoutError, ConnectionError)):
            return True
        sqlstate = getattr(current, "sqlstate", None)
        if sqlstate and (sqlstate in TRANSIENT_SQLSTATES or sqlstate.startswith("08")):
            return True
        current = current.__cause__ or current.__context__
    return False


# ── Connection strings ───────────────────────────────────────────────────────
# ClientInformation.ConnectionString is written by the Client Admin app in
# Npgsql (.NET) format: Host=…;Port=…;Database=…;Username=…;Password=…;SSL Mode=…
# psycopg needs libpq keywords (host, port, dbname, user, password, sslmode).
_NPGSQL_KEYS = {
    "host": "host", "server": "host",
    "port": "port",
    "database": "dbname", "db": "dbname",
    "username": "user", "user name": "user", "user id": "user", "userid": "user", "uid": "user",
    "password": "password", "pwd": "password",
    "ssl mode": "sslmode", "sslmode": "sslmode",
    "timeout": "connect_timeout",
    "application name": "application_name",
}
_SSL_MODES = {
    "disable": "disable", "allow": "allow", "prefer": "prefer", "require": "require",
    "verifyca": "verify-ca", "verify-ca": "verify-ca",
    "verifyfull": "verify-full", "verify-full": "verify-full",
}


def _split_conn_str(conn_str: str) -> dict[str, str]:
    """Splits Key=Value;Key=Value, allowing quoted values ("a;b" or 'a;b')
    the way NpgsqlConnectionStringBuilder writes them when a password
    contains ; or =."""
    params: dict[str, str] = {}
    i, n = 0, len(conn_str)
    while i < n:
        eq = conn_str.find("=", i)
        if eq == -1:
            break
        key = conn_str[i:eq].strip().strip(";").strip().lower()
        j = eq + 1
        while j < n and conn_str[j] == " ":
            j += 1
        if j < n and conn_str[j] in "\"'":
            quote = conn_str[j]
            j += 1
            value = []
            while j < n:
                if conn_str[j] == quote:
                    if j + 1 < n and conn_str[j + 1] == quote:  # doubled quote = literal quote
                        value.append(quote)
                        j += 2
                        continue
                    j += 1
                    break
                value.append(conn_str[j])
                j += 1
            val = "".join(value)
            semi = conn_str.find(";", j)
            i = n if semi == -1 else semi + 1
        else:
            semi = conn_str.find(";", j)
            end = n if semi == -1 else semi
            val = conn_str[j:end].strip()
            i = n if semi == -1 else semi + 1
        if key:
            params[key] = val
    return params


def to_psycopg_conninfo(conn_str: str) -> str:
    """
    Npgsql connection string -> libpq conninfo for psycopg. A string that is
    already a postgresql:// URL is returned unchanged. Unknown Npgsql keys
    (Trust Server Certificate, Pooling, …) are ignored: they have no libpq
    meaning.
    """
    if not conn_str:
        raise ValueError("Empty connection string")
    if conn_str.strip().lower().startswith(("postgresql://", "postgres://")):
        return conn_str.strip()

    kwargs: dict[str, str] = {}
    for key, value in _split_conn_str(conn_str).items():
        target = _NPGSQL_KEYS.get(key)
        if not target or value == "":
            continue
        if target == "sslmode":
            value = _SSL_MODES.get(value.strip().lower().replace(" ", ""), "prefer")
        kwargs[target] = value
    if "host" not in kwargs or "dbname" not in kwargs:
        raise ValueError("Connection string needs at least Host and Database")
    return psycopg.conninfo.make_conninfo(**kwargs)


def _connect(conninfo: str) -> psycopg.Connection:
    """One client-DB connection. autocommit is off (psycopg's default), so
    every write below happens in one transaction until commit()."""
    return psycopg.connect(conninfo, connect_timeout=15)


# ── Master DB: one reused connection ─────────────────────────────────────────
# Every calculation used to open 3 fresh connections to the master DB (client
# lookup + 2 log writes) — each a full network connect + login, which was
# ~95% of a calculation's time (the arithmetic itself is a few ms). One
# connection is kept open and shared under a lock; a broken one is replaced
# on next use.
_master_lock = threading.Lock()
_master_conn: Optional[psycopg.Connection] = None
_master_conninfo: Optional[str] = None


def _run_on_master(master_conn_str: str, work):
    """Runs work(cursor) on the shared master connection and commits. Retries
    once on a fresh connection if the kept one has gone stale."""
    global _master_conn, _master_conninfo
    conninfo = to_psycopg_conninfo(master_conn_str)
    with _master_lock:
        for attempt in (1, 2):
            try:
                if _master_conn is None or _master_conn.closed or _master_conninfo != conninfo:
                    if _master_conn is not None:
                        try:
                            _master_conn.close()
                        except psycopg.Error:
                            pass
                    _master_conn = _connect(conninfo)
                    _master_conninfo = conninfo
                with _master_conn.cursor() as cursor:
                    result = work(cursor)
                _master_conn.commit()
                return result
            except psycopg.Error:
                try:
                    _master_conn.rollback()
                except Exception:
                    pass
                try:
                    _master_conn.close()
                except Exception:
                    pass
                _master_conn = None
                if attempt == 2:
                    raise


def log_calculation(master_conn_str: str, client_code: str, entity_id: int,
                    version_id: int, year_id: int, status: str,
                    message: str = None, rows_processed: int = None,
                    started_at=None) -> int:
    """Insert or update calculation log. Returns log Id."""

    def work(cursor):
        if status == 'STARTED':
            # RETURNING gives the new Id in the same round trip.
            now = utc_now()
            cursor.execute("""
                INSERT INTO "CalculationLogs"
                    ("ClientCode", "EntityId", "VersionId", "YearId", "Status", "Message", "StartedAt", "CreatedAt")
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                RETURNING "Id"
            """, (client_code, entity_id, version_id, year_id, status, message, now, now))
            return int(cursor.fetchone()[0])

        cursor.execute("""
            UPDATE "CalculationLogs"
            SET "Status" = %s, "Message" = %s, "RowsProcessed" = %s, "CompletedAt" = %s
            WHERE "Id" = %s
        """, (status, message, rows_processed, utc_now(), started_at))
        return started_at  # reuse as id

    return _run_on_master(master_conn_str, work)


def log_calculation_complete(master_conn_str: str, client_code: str, entity_id: int,
                             version_id: int, year_id: int, status: str, message: str,
                             rows_processed: int, started_at_utc) -> None:
    """One finished log row (start + outcome) in a single write — for runs
    that don't need a STARTED row up front (metric change jobs log every step
    in their own job log)."""

    def work(cursor):
        cursor.execute("""
            INSERT INTO "CalculationLogs"
                ("ClientCode", "EntityId", "VersionId", "YearId", "Status", "Message",
                 "RowsProcessed", "StartedAt", "CompletedAt", "CreatedAt")
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        """, (client_code, entity_id, version_id, year_id, status, message, rows_processed,
              started_at_utc, utc_now(), started_at_utc))

    _run_on_master(master_conn_str, work)


# Client connection strings change almost never — cache each for a few
# minutes instead of asking the master DB on every calculation.
_CLIENT_CONN_TTL_SECONDS = 300
_client_conn_cache: dict[str, tuple[str, float]] = {}
_client_conn_lock = threading.Lock()


def get_connection_string_from_master(client_code: str) -> Optional[str]:
    """
    Connect to master DB and fetch connection string by client code.
    Master DB connection is read from environment variable.
    Cached per client for _CLIENT_CONN_TTL_SECONDS.
    Returns a psycopg conninfo string.
    """
    with _client_conn_lock:
        cached = _client_conn_cache.get(client_code)
        if cached and cached[1] > time.monotonic():
            return cached[0]

    conn_str = _resolve_connection_string(client_code)
    with _client_conn_lock:
        _client_conn_cache[client_code] = (conn_str, time.monotonic() + _CLIENT_CONN_TTL_SECONDS)
    return conn_str


def _resolve_connection_string(client_code: str) -> str:
    import os
    from dotenv import load_dotenv
    load_dotenv()

    master_conn_str = os.getenv("MASTER_DB_CONNECTION")

    try:
        # ClientCode is plain text (case-sensitive) in PostgreSQL; SQL Server
        # matched it case-insensitively, so keep that behaviour.
        def work(cursor):
            cursor.execute(
                'SELECT "ConnectionString" FROM "ClientInformation" WHERE lower("ClientCode") = lower(%s)',
                (client_code,)
            )
            return cursor.fetchone()

        row = _run_on_master(master_conn_str, work)

        if row is None:
            raise ValueError(f"No client found with code: {client_code}")

        # Local testing only: CLIENT_DB_OVERRIDE_<CLIENTCODE> (set in the
        # untracked .env.local) points this client at a local copy of its
        # database while the master DB stays shared. Same Npgsql format as
        # ClientInformation.ConnectionString.
        local_override = os.getenv(f"CLIENT_DB_OVERRIDE_{client_code.upper()}")
        if local_override:
            logger.info(f"[{client_code}] Using LOCAL database override (testing only).")
            return to_psycopg_conninfo(local_override)

        # Never log the connection string itself — it contains the password.
        logger.info(f"[{client_code}] Client connection resolved from master DB.")
        return to_psycopg_conninfo(row[0])

    except Exception as e:
        raise Exception(f"Master DB error: {str(e)}") from e


def _fetch_dicts(cursor) -> list[dict]:
    columns = [column.name for column in cursor.description]
    return [dict(zip(columns, row)) for row in cursor.fetchall()]


def get_sheet_data(conn_str: str, entity_id: int, version_id: int,
                   year_id: int, time_period_id: int,
                   product_id: int = None, project_id: int = None) -> list[dict]:
    """
    Fetch all SheetData rows for given filters from client DB.

    Scoped by TimePeriodId, not a fixed TimeId range — a bare TimeId means a
    different thing per template (CALENDAR/FINANCIAL top out at 12,
    PERIODS_13 goes to 13).

    product_id/project_id are accepted for call-signature compatibility but
    deliberately unused: a Driver metric can have several product/project
    CHILD rows alongside its own aggregate row (both null). The C# save path
    always sums children into that aggregate row before this service runs, so
    calculation must only ever read the aggregate row.

    Types returned: ids/TimeId/Type/TimeBehavior/TotalMethod as int, Amount as
    Decimal (numeric), Code/Name/Formula as str — the same as pyodbc gave.
    """
    try:
        with _connect(conn_str) as conn, conn.cursor() as cursor:
            cursor.execute("""
                SELECT
                    sd."Id"           AS "Id",
                    sd."MetricId"     AS "MetricId",
                    sd."TimeId"       AS "TimeId",
                    sd."Amount"       AS "Amount",
                    sd."Formula"      AS "Formula",
                    sd."Type"         AS "Type",
                    m."Code"::text    AS "MetricCode",
                    m."Name"::text    AS "MetricName",
                    m."TimeBehavior"  AS "TimeBehavior",
                    m."TotalMethod"   AS "TotalMethod"
                FROM "SheetData" sd
                INNER JOIN "Metrics" m ON sd."MetricId" = m."Id"
                WHERE sd."EntityId" = %s
                  AND sd."VersionId" = %s
                  AND sd."YearId" = %s
                  AND sd."TimePeriodId" = %s
                  AND sd."ProductId" IS NULL
                  AND sd."ProjectId" IS NULL
            """, (entity_id, version_id, year_id, time_period_id))
            rows = _fetch_dicts(cursor)

        logger.info(f"Sheet data fetched: {len(rows)} rows")
        return rows

    except Exception as e:
        raise Exception(f"Client DB fetch error: {str(e)}") from e


def get_period_order(conn_str: str, time_period_id: int) -> list[int]:
    """
    TimeIds of the year in the order they run, for this time-period template
    (financial years start mid-calendar, a 13-period year has an extra period).
    Lets database errors propagate unwrapped so callers can classify them.
    """
    with _connect(conn_str) as conn, conn.cursor() as cursor:
        cursor.execute('SELECT "Id" FROM "Times" ORDER BY "Id"')
        time_ids = [row[0] for row in cursor.fetchall()]
        cursor.execute(
            'SELECT "Template", "StartTimeId", "ExtraPeriodQuarter" FROM "TimePeriods" WHERE "Id" = %s',
            (time_period_id,))
        template = cursor.fetchone()
    return build_period_order(time_ids, *(template or (None, None, None)))


def get_opening_values(conn_str: str, entity_id: int, version_id: int, year_id: int, time_period_id: int,
                       period_order: list[int], job_id: int | None = None,
                       opening_lines: dict[str, str] | None = None) -> OpeningValues:
    """
    What the sheet's lags can read before its first period: last year's amounts of the same
    entity and version, and which "Opening balance from" line each metric has.

    Metric change jobs pass job_id, so last year's amounts come from the job's own staging
    where it recalculated them, and opening_lines, because live Metrics still has the old
    setting. "Last year" is the year whose code is one less (2026 -> 2025), as on the
    dashboard. Lets database errors propagate unwrapped so callers can classify them.
    """
    with _connect(conn_str) as conn, conn.cursor() as cursor:
        cursor.execute('SELECT "Code"::text, "Name"::text FROM "Versions" WHERE "Id" = %s', (version_id,))
        actual = is_actual_version(*(cursor.fetchone() or ()))

        cursor.execute('SELECT "Code"::text FROM "Years" WHERE "Id" = %s', (year_id,))
        row = cursor.fetchone()
        year_code = row[0].strip() if row and row[0] else ""
        last_year = {}
        if year_code.isdigit():
            cursor.execute("""
                SELECT m."Code"::text, sd."TimeId",
                       CASE WHEN s."Id" IS NULL THEN sd."Amount" ELSE s."Amount" END
                FROM "SheetData" sd
                INNER JOIN "Metrics" m ON sd."MetricId" = m."Id"
                LEFT JOIN "SheetDataStaging" s ON s."SheetDataId" = sd."Id" AND s."JobId" = %s
                WHERE sd."EntityId" = %s AND sd."VersionId" = %s AND sd."TimePeriodId" = %s
                  AND sd."YearId" = (SELECT MIN("Id") FROM "Years" WHERE "Code"::text = %s AND NOT "IsDeleted")
                  AND sd."ProductId" IS NULL AND sd."ProjectId" IS NULL
            """, (job_id, entity_id, version_id, time_period_id, str(int(year_code) - 1)))
            last_year = {(code, time_id): amount for code, time_id, amount in cursor.fetchall()}

        if opening_lines is None:
            cursor.execute("""
                SELECT m."Code"::text, o."Code"::text
                FROM "Metrics" m INNER JOIN "Metrics" o ON o."Id" = m."OpeningBalanceMetricId"
            """)
            opening_lines = dict(cursor.fetchall())

    return OpeningValues(period_order, last_year, opening_lines, actual)


def get_metric_dependency_edges(conn_str: str) -> list[tuple[str, str, int]]:
    """
    Fetch persisted formula-dependency edges as (depends_on_code, metric_code,
    period_offset) — offset 0 = this period, -1 = last period. The same
    MetricDependencies table MetricRepository (C#) maintains and cycle-checks at
    formula-save-time.
    """
    try:
        with _connect(conn_str) as conn, conn.cursor() as cursor:
            cursor.execute("""
                SELECT dm."Code"::text AS "DependsOnCode", m."Code"::text AS "MetricCode",
                       md."PeriodOffset"
                FROM "MetricDependencies" md
                INNER JOIN "Metrics" m ON md."MetricId" = m."Id"
                INNER JOIN "Metrics" dm ON md."DependsOnMetricId" = dm."Id"
            """)
            edges = [(row[0], row[1], row[2]) for row in cursor.fetchall()]
        logger.info(f"Dependency edges fetched: {len(edges)}")
        return edges

    except Exception as e:
        raise Exception(f"Client DB dependency fetch error: {str(e)}") from e


def save_calculated_amounts(conn_str: str, updates: list[dict], total_updates: list[dict],
                            entity_id: int, version_id: int, year_id: int, time_period_id: int):
    """
    Save calculated Amount values back to SheetData, in one transaction.
    updates = [{ "id": 1, "amount": 5000.00 }, ...]
    executemany sends all rows in one pipelined batch (psycopg 3), so a
    30-metric x 12-period sheet is not 360 separate round trips.
    """
    try:
        with _connect(conn_str) as conn:
            with conn.cursor() as cursor:
                if updates:
                    cursor.executemany(
                        'UPDATE "SheetData" SET "Amount" = %s WHERE "Id" = %s',
                        [(to_sql_amount(item["amount"]), int(item["id"])) for item in updates]
                    )

                # TotalAmount is kept on the TimeId = 1 aggregate row of each
                # metric, scoped to this sheet only (entity / version / year /
                # time period) and never a product/project child row.
                if total_updates:
                    cursor.executemany(
                        """
                        UPDATE "SheetData"
                        SET "TotalAmount" = %s
                        WHERE "MetricId" = %s AND "TimeId" = 1 AND "TimePeriodId" = %s
                          AND "EntityId" = %s AND "VersionId" = %s AND "YearId" = %s
                          AND "ProductId" IS NULL AND "ProjectId" IS NULL
                        """,
                        [(to_sql_amount(item["total_amount"]), int(item["metric_id"]),
                          time_period_id, entity_id, version_id, year_id) for item in total_updates]
                    )
            # Leaving the `with conn` block commits (or rolls back on error).

    except Exception as e:
        raise Exception(f"Client DB save error: {str(e)}") from e


# ── Metric change jobs: staging read/write ──────────────────────────────────
# A MetricChangeJob recalculates into SheetDataStaging (one copy of each live
# SheetData row per job scope, with the job's NEW formula already written onto
# it by the .NET worker). Live SheetData is never read or written here.
# These deliberately let database errors propagate unwrapped, so the endpoint
# can tell a transient DB failure (retry) from a permanent one.

def get_staging_data(conn_str: str, job_id: int, scope_id: int) -> list[dict]:
    """
    Same row shape as get_sheet_data, read from the job's staging rows for one
    scope. Id is the STAGING row id (bigint), so save_staging_amounts writes
    back to staging. Aggregate rows only (ProductId/ProjectId NULL).
    """
    with _connect(conn_str) as conn, conn.cursor() as cursor:
        cursor.execute("""
            SELECT
                s."Id"           AS "Id",
                s."MetricId"     AS "MetricId",
                s."TimeId"       AS "TimeId",
                s."Amount"       AS "Amount",
                s."Formula"      AS "Formula",
                s."Type"         AS "Type",
                m."Code"::text   AS "MetricCode",
                m."Name"::text   AS "MetricName",
                m."TimeBehavior" AS "TimeBehavior",
                m."TotalMethod"  AS "TotalMethod"
            FROM "SheetDataStaging" s
            INNER JOIN "Metrics" m ON s."MetricId" = m."Id"
            WHERE s."JobId" = %s
              AND s."ScopeId" = %s
              AND s."ProductId" IS NULL
              AND s."ProjectId" IS NULL
        """, (job_id, scope_id))
        rows = _fetch_dicts(cursor)
    logger.info(f"[job {job_id} scope {scope_id}] Staging data fetched: {len(rows)} rows")
    return rows


def save_staging_amounts(conn_str: str, job_id: int, scope_id: int,
                         updates: list[dict], total_updates: list[dict]) -> None:
    """
    Writes calculated Amount / TotalAmount back to the job's staging rows for
    one scope, in a single transaction — a failure part-way leaves nothing
    half-written. Safe to re-run (a retry just overwrites the same rows with
    the same results), so the worker never has to clean up before retrying.
    """
    with _connect(conn_str) as conn:
        with conn.cursor() as cursor:
            if updates:
                cursor.executemany(
                    'UPDATE "SheetDataStaging" SET "Amount" = %s WHERE "Id" = %s AND "JobId" = %s AND "ScopeId" = %s',
                    [(to_sql_amount(item["amount"]), int(item["id"]), job_id, scope_id) for item in updates]
                )

            # Same TimeId = 1 convention as save_calculated_amounts, scoped to
            # this job's scope only.
            if total_updates:
                cursor.executemany(
                    """
                    UPDATE "SheetDataStaging"
                    SET "TotalAmount" = %s
                    WHERE "MetricId" = %s AND "JobId" = %s AND "ScopeId" = %s AND "TimeId" = 1
                      AND "ProductId" IS NULL AND "ProjectId" IS NULL
                    """,
                    [(to_sql_amount(item["total_amount"]), int(item["metric_id"]), job_id, scope_id)
                     for item in total_updates]
                )
        # Leaving the `with conn` block commits, or rolls back on any error.
