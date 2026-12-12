"""Reviewed calibration parameters for audit ranking and patrol budgets.

These values are operational policy knobs rather than protocol versions. Keep
them centralized so a tuning change is explicit, reviewable, and backed by
episode evidence instead of being hidden inside ranking logic.
"""

# Change budget defaults only from patrol payload-size and reviewer-throughput evidence.
from cruxible_client.contracts._read_limits import (
    AUDIT_BUDGET_DEFAULT_MAX_BYTES as AUDIT_BUDGET_DEFAULT_MAX_BYTES,
)
from cruxible_client.contracts._read_limits import (
    AUDIT_BUDGET_DEFAULT_MAX_ROWS as AUDIT_BUDGET_DEFAULT_MAX_ROWS,
)
from cruxible_client.contracts._read_limits import (
    AUDIT_BUDGET_MAX_MAX_BYTES as AUDIT_BUDGET_MAX_MAX_BYTES,
)
from cruxible_client.contracts._read_limits import (
    AUDIT_BUDGET_MAX_MAX_ROWS as AUDIT_BUDGET_MAX_MAX_ROWS,
)
from cruxible_client.contracts._read_limits import (
    AUDIT_BUDGET_MIN_MAX_BYTES as AUDIT_BUDGET_MIN_MAX_BYTES,
)
from cruxible_client.contracts._read_limits import (
    AUDIT_BUDGET_MIN_MAX_ROWS as AUDIT_BUDGET_MIN_MAX_ROWS,
)

# Change stake weights only if dependency or demand counts mis-rank reviewed patrols.
AUDIT_STAKE_BASE = 1
AUDIT_DEPENDENT_STAKE_WEIGHT = 1
AUDIT_CONSUMPTION_STAKE_WEIGHT = 1
# Change weakness weights only after comparing each mechanical signal with review yield.
AUDIT_WEAKNESS_BASE = 1
AUDIT_WEAKNESS_SIGNAL_WEIGHT = 1
# Change only if the audited row model adds or removes a mechanical weakness signal.
AUDIT_WEAKNESS_SIGNAL_COUNT = 4
# Change only if one effective control component ceases to mean zero corroboration.
AUDIT_CORROBORATED_CONTROL_COMPONENT_MINIMUM = 2
# Change only from measured capture-expiry lead time needed by reviewers.
AUDIT_NEAR_FRESHNESS_HORIZON_DIVISOR = 4
# Change staleness weight only if generation age over- or under-ranks verified claims.
AUDIT_STALENESS_BASE = 1
# Change rank weights only from replayed patrol-yield comparisons.
AUDIT_RANK_STAKE_WEIGHT = 1
AUDIT_RANK_WEAKNESS_WEIGHT = 1
AUDIT_RANK_STALENESS_WEIGHT = 1


# Import observers may attach metadata while another thread reloads this module.
__all__ = [name for name in list(globals()) if name.isupper()]
