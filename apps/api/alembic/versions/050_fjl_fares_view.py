"""FJL (Fjord Line) flat fares view + partial indexes for the WinAir-family UX.

FJL joins the WinAir-family dashboard experience (tab bar, top filter bar,
Latest Prices, alerts). Every one of those reads ONE relation per tenant, and
the existing FJL view cannot serve them:

* ``vw_cfl_cpi_fjl_snapshot`` drops every unpriced row (``total_fare > 0``),
  so nothing reading it can tell "closed" from "no sailing";
* it carries the raw ``curr_code``, which is wrong on closed rows -- they are
  stamped EUR by the ingestion default whatever market they came from;
* own vs competitor, operator name and point-of-sale market all have to be
  re-derived from the ``source`` URL by every consumer.

``vw_cfl_fjl_fares`` does that derivation once. One row per scraped fare
(source x route x sailing), same grain as the base table -- NO pairing, NO
aggregation, NO FX conversion. FJL fares are per-currency rows: each point of
sale (Norwegian / Danish / German website) quotes its own currency, and every
consumer must aggregate WITHIN one currency. ``currency`` here is derived from
the point of sale in ``source`` (fjordline.com/nb, colorline.no -> NOK; /dk,
.dk -> DKK; /de, .de -> EUR), which equals ``curr_code`` on every priced row
and repairs the closed rows.

Additive only: the existing view, table and Superset dataset 5 are untouched.
The view is CREATE OR REPLACE and the indexes IF NOT EXISTS, so this migration
is safe to re-run over objects created by hand from the same SQL.

Indexes are partial on tenant_code = 'FJL' and built CONCURRENTLY (049's
pattern, incl. the invalid-leftover rebuild): ``ix_cfl_snap_fjl_grid`` makes
``max(cap_date)`` an index-only scan and serves every ``cap_date =`` read (the
name routers/cfl.py has long referred to); ``ix_cfl_snap_fjl_history`` serves
the per-sailing fare history (route + departure date across captures).

Pure SQL, no app imports (040's rule).

Revision ID: 050
Revises: 049
Create Date: 2026-12-02
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "050"
down_revision: Union[str, None] = "049"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


# Point of sale from the scraped URL: TLD (.no/.dk/.de) or locale path segment
# (/nb, /dk, /de, /nb-no ...). Case-insensitive. NULL when unrecognised, and
# the outer COALESCE then falls back to the stored curr_code.
_POS_MARKET_SQL = r"""
    CASE
        WHEN s.source ~* '\.no(/|$)' OR s.source ~* '/(nb|no|nn)(-[a-z]{2})?(/|$)' THEN 'NO'
        WHEN s.source ~* '\.dk(/|$)' OR s.source ~* '/(dk|da)(-[a-z]{2})?(/|$)'    THEN 'DK'
        WHEN s.source ~* '\.de(/|$)' OR s.source ~* '/de(-[a-z]{2})?(/|$)'         THEN 'DE'
    END
"""

VIEW_SQL = rf"""
CREATE OR REPLACE VIEW vw_cfl_fjl_fares AS
SELECT
    x.id,
    x.tenant_code,
    x.cap_date,
    x.cap_time,
    x.org,
    x.dest,
    x.org || ' → ' || x.dest                                       AS route,
    x.source,
    CASE
        WHEN x.source ILIKE '%fjordline%'          THEN 'Fjord Line'
        WHEN x.source ILIKE '%colorline%'          THEN 'Color Line'
        WHEN x.source ILIKE '%gonordiccruiseline%' THEN 'Go Nordic'
        WHEN x.source ILIKE '%dfds%'               THEN 'DFDS'
        ELSE split_part(split_part(x.source, '//', 2), '/', 1)
    END                                                            AS operator,
    CASE WHEN x.source ILIKE '%fjordline%'
         THEN 'reference' ELSE 'competitor' END                    AS role,
    x.pos_market                                                   AS market,
    COALESCE(
        CASE x.pos_market WHEN 'NO' THEN 'NOK' WHEN 'DK' THEN 'DKK'
                          WHEN 'DE' THEN 'EUR' END,
        NULLIF(NULLIF(TRIM(x.curr_code), ''), 'N/A')
    )                                                              AS currency,
    x.out_dep_date                                                 AS travel_date,
    -- A closed ('C') row is a whole-day marker whose time is the ingestion
    -- wall clock, not a sailing: no times for it.
    CASE WHEN x.is_closed THEN NULL
         ELSE to_char(x.out_dep_time, 'HH24:MI') END               AS dep_time,
    CASE WHEN x.is_closed THEN NULL
         ELSE to_char(x.out_arr_time, 'HH24:MI') END               AS arr_time,
    -- out_arr_date does not roll over at midnight in the feed (the 22:50
    -- sailing arrives "before" it leaves), so a negative span gains one day;
    -- anything still negative is bad data and stays NULL.
    CASE
        WHEN x.is_closed OR x.dur_raw IS NULL THEN NULL
        WHEN x.dur_raw >= 0 THEN x.dur_raw
        WHEN x.dur_raw + 1440 >= 0 THEN x.dur_raw + 1440
    END                                                            AS duration_min,
    (x.out_dep_date - x.cap_date)                                  AS days_left,
    CASE
        WHEN (x.out_dep_date - x.cap_date) <= 7  THEN '00-07'
        WHEN (x.out_dep_date - x.cap_date) <= 14 THEN '08-14'
        WHEN (x.out_dep_date - x.cap_date) <= 30 THEN '15-30'
        WHEN (x.out_dep_date - x.cap_date) <= 60 THEN '31-60'
        ELSE '60+'
    END                                                            AS dtd_bucket,
    NULLIF(TRIM(x.out_equip_name), '')                             AS ship,
    CASE
        WHEN upper(replace(replace(replace(TRIM(x.trip_type), '-', ''), '_', ''), ' ', ''))
             IN ('ONEWAY', 'OW')                                   THEN 'OW'
        WHEN upper(replace(replace(replace(TRIM(x.trip_type), '-', ''), '_', ''), ' ', ''))
             IN ('RETURN', 'RT', 'ROUNDTRIP')                      THEN 'RT'
        WHEN upper(TRIM(x.trip_type)) = 'CRUISE'                   THEN 'CRUISE'
        ELSE upper(NULLIF(TRIM(x.trip_type), ''))
    END                                                            AS trip_type,
    NULLIF(TRIM(x.prod_family), '')                                AS product,
    NULLIF(TRIM(x.out_cab_type), '')                               AS cabin_type,
    NULLIF(TRIM(x.out_cabin_desc), '')                             AS cabin_desc,
    x.out_num_pax                                                  AS num_pax,
    NULLIF(TRIM(x.veh_size), '')                                   AS veh_size,
    x.out_num_seats                                                AS seats,
    -- 0.00 means "no fare" in this feed, never a price of zero.
    NULLIF(x.total_fare, 0)                                        AS fare,
    x.out_per_pax_fare                                             AS pax_fare,
    x.out_veh_fare                                                 AS veh_fare,
    x.out_cab_fare                                                 AS cab_fare,
    x.out_taxes                                                    AS taxes,
    CASE WHEN x.total_fare > 0 THEN 'on_sale'
         WHEN x.is_closed      THEN 'closed'
         ELSE 'no_fare' END                                        AS availability_status,
    x.out_avail                                                    AS avail_code
FROM (
    SELECT
        s.*,
        {_POS_MARKET_SQL}                                          AS pos_market,
        (TRIM(s.out_avail) = 'C' AND COALESCE(s.total_fare, 0) = 0) AS is_closed,
        CASE WHEN s.out_dep_time IS NULL OR s.out_arr_time IS NULL THEN NULL
             ELSE (EXTRACT(EPOCH FROM (
                     (COALESCE(s.out_arr_date, s.out_dep_date) + s.out_arr_time)
                   - (s.out_dep_date + s.out_dep_time))) / 60)::int
        END                                                        AS dur_raw
      FROM cfl_cpi_snapshot s
     WHERE s.tenant_code = 'FJL'
       AND TRIM(BOTH FROM s.dest) <> ''
) x
"""

# index name -> column list; both partial on the FJL partition.
_INDEXES = {
    "ix_cfl_snap_fjl_grid": "cap_date, cap_time, id",
    "ix_cfl_snap_fjl_history": "org, dest, out_dep_date, cap_date",
}


def upgrade() -> None:
    op.execute(VIEW_SQL)
    # Same grants as vw_cfl_cpi_fjl_snapshot (cpi owns it; cpi_app reads it).
    op.execute("GRANT SELECT ON vw_cfl_fjl_fares TO cpi_app")

    with op.get_context().autocommit_block():
        conn = op.get_bind()
        for name, cols in _INDEXES.items():
            valid = conn.execute(
                sa.text(
                    "SELECT i.indisvalid FROM pg_index i "
                    "JOIN pg_class c ON c.oid = i.indexrelid WHERE c.relname = :name"
                ),
                {"name": name},
            ).scalar()
            if valid is False:
                conn.execute(sa.text(f"DROP INDEX CONCURRENTLY IF EXISTS {name}"))
            conn.execute(sa.text(
                f"CREATE INDEX CONCURRENTLY IF NOT EXISTS {name} "
                f"ON cfl_cpi_snapshot ({cols}) "
                f"WHERE tenant_code::text = 'FJL'"
            ))


def downgrade() -> None:
    with op.get_context().autocommit_block():
        conn = op.get_bind()
        for name in _INDEXES:
            conn.execute(sa.text(f"DROP INDEX CONCURRENTLY IF EXISTS {name}"))
    op.execute("DROP VIEW IF EXISTS vw_cfl_fjl_fares")
