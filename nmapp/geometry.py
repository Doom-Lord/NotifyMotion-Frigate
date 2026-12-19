# SPDX-License-Identifier: GPL-3.0-or-later
"""The shapes' math lives in the service package (the DVR picture uses it too)."""
from notifymotion.geometry import (Point, clamp01, contain_rect, coords_str, line_strips, nearest,  # noqa: F401
                                   offset_from_line, parse_coords, side_label_points)
