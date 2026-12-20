# SPDX-License-Identifier: GPL-3.0-or-later
"""The shapes' math lives in the service package (the alarm rules use it too)."""
from notifymotion.geometry import Point, clamp01, contain_rect, coords_str, nearest, parse_coords  # noqa: F401
