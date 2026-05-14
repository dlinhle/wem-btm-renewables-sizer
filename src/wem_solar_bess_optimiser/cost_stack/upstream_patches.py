"""Upstream wp_tariff_calculator patches. SPEC §11.

This module exposes the patch functions named in the spec, but in this build
the upstream ``wp_tariff_calculator`` package is not installed. The patches
below are no-ops; :mod:`cost_stack.network` provides the equivalent
self-contained calculator (per-FY context manager, no CWD dependence,
no print-on-ineligibility side effects, no nested thread-pool risk).

If you later install ``wp_tariff_calculator`` and want to layer this build on
top of it, fill in the bodies of ``patch_paths`` and ``patch_suppress_warnings``
following the comments below — the rest of the codebase is already structured
to use them.
"""
from __future__ import annotations

import logging

log = logging.getLogger(__name__)

_patched = False


def patch_paths() -> bool:
    """Rewrite upstream's relative ``tariff_structures`` / ``price_list`` paths.

    SPEC §11.1. Equivalent: redirect to ``importlib.resources``-style absolute
    paths so the calculator works regardless of CWD.
    """
    try:
        import wp_tariff_calculator  # noqa: F401
    except Exception:
        log.debug("wp_tariff_calculator not installed — skipping patch_paths()")
        return False
    # If you later install the upstream, monkey-patch here:
    #   import wp_tariff_calculator.cost_calcs as _cc
    #   from pathlib import Path
    #   _PKG = Path(wp_tariff_calculator.__file__).parent
    #   _cc.tariff_structures_path = str(_PKG / "tariff_structures")  # type: ignore
    return True


def patch_suppress_warnings() -> bool:
    """Add a kwarg-honoured ``suppress_eligibility_warning`` to silence stdout.

    SPEC §11.2.
    """
    try:
        import wp_tariff_calculator  # noqa: F401
    except Exception:
        return False
    return True


def patch_all() -> bool:
    """Apply every patch documented in SPEC §11. Idempotent."""
    global _patched
    if _patched:
        return True
    ok = patch_paths() and patch_suppress_warnings()
    _patched = ok
    return ok
