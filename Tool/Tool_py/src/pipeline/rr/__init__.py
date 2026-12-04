"""Attempt-scoped rr diagnostics for executable blackbox repair."""

from .repair_tools import (
    BLACKBOX_RR_REPAIR_GUIDE,
    RrRepairToolset,
    register_blackbox_rr_tools,
)

__all__ = [
    "BLACKBOX_RR_REPAIR_GUIDE",
    "RrRepairToolset",
    "register_blackbox_rr_tools",
]
