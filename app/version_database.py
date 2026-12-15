"""
Client-DB access for the version copy/delete calculation (VersionJobSheetStaging).

Separate from the live-sheet and metric-change code paths in app/database.py — it only
shares the connection and amount helpers. Database errors are deliberately NOT wrapped,
so the endpoint can tell a transient DB failure (retry) from a permanent one.

Names keep their SQL Server spelling and are double-quoted (see app/database.py).
"""
import logging

from app.database import _connect, _fetch_dicts, to_sql_amount

logger = logging.getLogger(__name__)


def get_version_staging_rows(conn_str: str, job_id: int, scope_id: int) -> list[dict]:
    """
    Same row shape as database.get_sheet_data, read from the job's staging rows for one
    scope. Id is the STAGING row id, so the save below writes back to staging. Aggregate
    rows only (ProductId/ProjectId NULL): product/project children are summed into the
    aggregate row before staging, and calculation must never read a child row.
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
            FROM "VersionJobSheetStaging" s
            INNER JOIN "Metrics" m ON s."MetricId" = m."Id"
            WHERE s."JobId" = %s
              AND s."ScopeId" = %s
              AND s."ProductId" IS NULL
              AND s."ProjectId" IS NULL
        """, (job_id, scope_id))
        rows = _fetch_dicts(cursor)
    logger.info(f"[version job {job_id} scope {scope_id}] Staging rows fetched: {len(rows)}")
    return rows


def save_version_staging_amounts(conn_str: str, job_id: int, scope_id: int,
                                 updates: list[dict], total_updates: list[dict]) -> int:
    """
    Writes calculated Amount / TotalAmount back to the job's staging rows for one scope,
    in a single transaction — a failure part-way leaves nothing half-written. Safe to
    re-run (a retry clears the scope's totals first, then rewrites everything), so the
    worker never has to clean up before retrying.

    TotalAmount lives on ONE row per metric (the readers take the single non-null one):
    the TimeId = 1 row when the sheet has it (same convention as a normal save), otherwise
    the lowest TimeId of the sheet — a partial copy / delete may not contain period 1.

    Returns the number of metrics that ended up with a total.
    """
    with _connect(conn_str) as conn:
        with conn.cursor() as cursor:
            # Idempotent re-run: forget any totals a previous attempt wrote for this scope.
            cursor.execute(
                'UPDATE "VersionJobSheetStaging" SET "TotalAmount" = NULL WHERE "JobId" = %s AND "ScopeId" = %s',
                (job_id, scope_id))

            if updates:
                cursor.executemany(
                    'UPDATE "VersionJobSheetStaging" SET "Amount" = %s '
                    'WHERE "Id" = %s AND "JobId" = %s AND "ScopeId" = %s',
                    [(to_sql_amount(item["amount"]), int(item["id"]), job_id, scope_id)
                     for item in updates]
                )

            if total_updates:
                cursor.executemany(
                    """
                    UPDATE "VersionJobSheetStaging" t
                    SET "TotalAmount" = %s
                    WHERE t."JobId" = %s AND t."ScopeId" = %s AND t."MetricId" = %s
                      AND t."ProductId" IS NULL AND t."ProjectId" IS NULL
                      AND t."TimeId" = (
                          SELECT CASE WHEN SUM(CASE WHEN x."TimeId" = 1 THEN 1 ELSE 0 END) > 0
                                      THEN 1 ELSE MIN(x."TimeId") END
                          FROM "VersionJobSheetStaging" x
                          WHERE x."JobId" = t."JobId" AND x."ScopeId" = t."ScopeId"
                            AND x."MetricId" = t."MetricId"
                            AND x."ProductId" IS NULL AND x."ProjectId" IS NULL)
                    """,
                    [(to_sql_amount(item["total_amount"]), job_id, scope_id, int(item["metric_id"]))
                     for item in total_updates]
                )

            cursor.execute("""
                SELECT COUNT(*) FROM (
                    SELECT "MetricId"
                    FROM "VersionJobSheetStaging"
                    WHERE "JobId" = %s AND "ScopeId" = %s AND "ProductId" IS NULL AND "ProjectId" IS NULL
                    GROUP BY "MetricId"
                    HAVING SUM(CASE WHEN "TotalAmount" IS NOT NULL THEN 1 ELSE 0 END) = 1
                ) q
            """, (job_id, scope_id))
            metrics_with_total = int(cursor.fetchone()[0])
        # Leaving the `with conn` block commits, or rolls back on any error.
    return metrics_with_total
