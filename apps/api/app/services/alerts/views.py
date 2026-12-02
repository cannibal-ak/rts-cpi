"""Tenant code → snapshot view whitelist for the alerts evaluator.

View names are interpolated into raw SQL, so they may only ever come from a
whitelist. `airline.py` already owns the canonical map, but it is duplicated
inline three more times in that module (lines ~106, ~205, ~253) and its own
comment documents the duplication as known debt. Adding a fifth copy here would
make that worse, so this module derives from the canonical one instead and a
test asserts the two cannot drift.

Deriving rather than re-declaring also means onboarding a tenant to alerting is
one entry in `AIRLINE_VIEW_MAP` plus one env var, never a second place to
forget.

CRUISE/FERRY TENANTS (FJL) read a different relation SHAPE, not just a
different relation. The airline views pair our fare and one competitor's on the
same row (ref_* / comp_*); `vw_cfl_fjl_fares` is flat — one row per scraped fare
per operator, with a `role` column saying whose it is and a `currency` per point
of sale. So FJL is registered HERE only, never in AIRLINE_VIEW_MAP (that map is
the airline grid's whitelist, and a ferry view there would be read with airline
column names), and `source_kind` tells queries.py which loader shape to use.
"""
from __future__ import annotations

from app.routers.airline import AIRLINE_VIEW_MAP

# The two source shapes the evaluator knows how to read.
SOURCE_AIRLINE = "airline"
SOURCE_CFL = "cfl"

# Every airline entry is AIRLINE_VIEW_MAP's own, unchanged; the ferry tenant is
# added alongside. A separate name so alerting can read a relation the grid's
# whitelist does not carry.
ALERT_VIEW_MAP: dict[str, str] = {**AIRLINE_VIEW_MAP, "FJL": "vw_cfl_fjl_fares"}

# Tenants whose view is NOT airline-shaped. Anything absent is airline, so the
# six airline tenants take exactly the path they always took.
_SOURCE_KIND: dict[str, str] = {"FJL": SOURCE_CFL}


class UnknownTenantView(KeyError):
    """Raised when a tenant code has no whitelisted snapshot view."""


def resolve_view(tenant_code: str) -> str:
    """Return the snapshot view for a tenant code, or raise.

    Raising rather than returning a default is deliberate: a default would mean
    silently evaluating one tenant's rules against another tenant's fares.
    """
    code = (tenant_code or "").strip().upper()
    try:
        return ALERT_VIEW_MAP[code]
    except KeyError as exc:
        raise UnknownTenantView(
            f"tenant {code!r} has no snapshot view registered for alerting"
        ) from exc


def is_alertable(tenant_code: str) -> bool:
    return (tenant_code or "").strip().upper() in ALERT_VIEW_MAP


def source_kind(tenant_code: str) -> str:
    """Which loader shape a tenant's view needs: 'airline' (default) or 'cfl'."""
    return _SOURCE_KIND.get((tenant_code or "").strip().upper(), SOURCE_AIRLINE)
