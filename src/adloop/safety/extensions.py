"""Plan families a host application adds to the preview/apply flow.

AdLoop's own write tools route their plans by operation prefix inside
``confirm_and_apply``. A host that serves AdLoop (a hosted deployment with
settings of its own, say) can register a further family here, so its
changes go through the same gate: a draft stores a plan, the user sees
the preview (or the approval card), the dry run re-checks, two-phase apply
and the audit log apply unchanged.

Nothing registers a family in a plain self-hosted install.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Callable

Handler = Callable[[object, object], dict]


@dataclass(frozen=True)
class PlanFamily:
    prefix: str
    # What the dry run and apply messages call the target ("AdLoop Cloud").
    label: str
    # Re-reads the target and re-checks the plan; raises when the apply
    # would fail. Returns the checks for the dry-run response.
    preflight: Handler
    # Carries the plan out; returns the result for the apply response.
    apply: Handler
    # False for changes that touch no ad platform or analytics account,
    # such as the host's own settings: the "live changes off" safety switch
    # (safety.require_dry_run) guards ad accounts and does not force their
    # dry run. Two-phase apply and the approval still hold.
    ad_account_change: bool = True
    # What applying does, for the approval card: (operation, changes) ->
    # (English, German) or None.
    effect: Callable[[str, dict], tuple[str, str] | None] | None = None


_FAMILIES: dict[str, PlanFamily] = {}


def register_plan_family(
    prefix: str,
    *,
    label: str,
    preflight: Handler,
    apply: Handler,
    ad_account_change: bool = True,
    effect: Callable[[str, dict], tuple[str, str] | None] | None = None,
) -> None:
    """Route plans whose operation starts with ``prefix`` to these handlers.

    The prefix must end with an underscore and may not shadow a built-in
    family.
    """
    if not prefix.endswith("_"):
        raise ValueError("A plan family prefix ends with '_'.")
    if prefix in _BUILT_IN_PREFIXES:
        raise ValueError(f"'{prefix}' is a built-in plan family.")
    _FAMILIES[prefix] = PlanFamily(prefix, label, preflight, apply, ad_account_change, effect)


def unregister_plan_family(prefix: str) -> None:
    _FAMILIES.pop(prefix, None)


def family_for(operation: str) -> PlanFamily | None:
    for prefix, family in _FAMILIES.items():
        if operation.startswith(prefix):
            return family
    return None


_BUILT_IN_PREFIXES = frozenset({"reddit_", "microsoft_", "linkedin_", "meta_", "gtm_", "gsc_", "upload_"})
