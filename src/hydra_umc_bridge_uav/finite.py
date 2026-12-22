# =============================================================================
# HYDRA-UMC-BRIDGE-UAV - src/hydra_umc_bridge_uav/finite.py
# Copyright (C) 2026 JuanenRac (Electro Hobby 3D) <electrohobby3d@gmail.com>
# GPL-3.0-or-later - see LICENSE
# =============================================================================
"""Whether a number from outside is finite, without a crash for an integer that does not fit in a float."""
from __future__ import annotations

import math
import re


def is_finite(value: int | float) -> bool:
    """`math.isfinite`, except that an integer too large for a float (JSON allows any size) is not finite instead of raising OverflowError."""
    try:
        return math.isfinite(value)
    except OverflowError:
        return False


_PLAIN_NUMBER = re.compile(r"[0-9]+(?:\.[0-9]+)?\Z")


def plain_number(text: str) -> float | None:
    """A number written as plain ASCII digits (``30`` or ``0.25``), or None for any other text.

    ``float()`` alone also takes ``1_0``, digits of other scripts, ``1e3``, ``inf`` and ``nan``, so a setting written in
    one of those ways would be read as a different value than the text says."""
    text = text.strip()
    return float(text) if _PLAIN_NUMBER.match(text) else None
