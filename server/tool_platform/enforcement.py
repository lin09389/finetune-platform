"""Runtime-neutral tool enforcement contract.

``DeepAgentsEnforcementCapability`` describes how strongly the platform
boundary guards a canonical tool.  It is shared by the DeepAgents contract
adapter, the Pi runtime tool bridge, and the Canonical Tool Gateway, so it
must live in a module that none of those owners needs the others for.  The
DeepAgents adapter re-exports it for compatibility; this module is the
single source of truth.
"""

from __future__ import annotations

from enum import StrEnum


class DeepAgentsEnforcementCapability(StrEnum):
    """Strength of the current platform boundary for a DeepAgents tool."""

    HIDDEN_AND_ENFORCED = "hidden_and_enforced"
    VISIBLE_BUT_ENFORCED = "visible_but_enforced"
    UNSUPPORTED = "unsupported"
