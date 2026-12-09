"""
"Separate panels" output: every panel is cut as its own piece, and the folds of
the joined pattern become tab-and-slot joints instead.

Lives next to (not inside) the frozen `binflatten` engine: it post-processes
the engine's FlatPattern and hands the result back to the engine's own
build_geometry / to_svg / to_dxf, so kerf, layers and labels behave as usual.

Joint at every fold between panels A and B
------------------------------------------
* Tab panel (B): the wall of a floor/wall pair, otherwise the fold's panel_b.
  Its joint edge is retracted by one material thickness `t`, and `tab_count`
  tabs of depth `t * tab_depth_factor` stick out of the retracted edge, so
  the panel keeps its overall height — the last `t` is the tab.
* Slot panel (A): gets matching through-slots, parallel to the fold line,
  centred `slot_inset_factor * t` inside A's edge. Slot size is tab width
  + clearance by `t` + clearance (the tab passes through A's thickness).

Folds are joined at their CAD dihedral (the machine's slanted walls), but the
slot is cut square — the tab is thin stock and tilts in it.
"""

from __future__ import annotations

from dataclasses import dataclass, asdict, fields

import numpy as np
from shapely.geometry import Polygon

from binflatten.unfold import FlatPattern, Panel2D


@dataclass
class SeparateParams:
    separate_panels: bool = False       # master switch
    joint_tab_width_mm: float = 12.0
    joint_tab_gap_mm: float = 12.0      # target gap between tabs (sets the count)
    joint_tab_depth_factor: float = 1.0  # tab length, ×thickness
    joint_slot_inset_factor: float = 1.5  # slot centre from A's edge, ×thickness
    joint_slot_clearance_mm: float = 0.2
    # Tip flare per side, applied to BOTH the fold-joint tabs and the corner
    # seam tabs so every tab on a panel has the same shape. 0 = straight.
    joint_dovetail_mm: float = 0.0
    layout_gap_mm: float = 6.0          # spacing between panels on the sheet
    layout_sheet_width_mm: float = 600.0  # shelf-pack rows wrap at this width

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict) -> "SeparateParams":
        known = {f.name: f.type for f in fields(cls)}
        clean = {}
        for k, v in d.items():
            if k not in known or v is None:
                continue
            if known[k] in ("bool", bool):
                clean[k] = str(v).lower() in ("1", "true", "on", "yes")
            else:
                clean[k] = float(v)
        return cls(**clean)


def _poly_pts(poly: Polygon) -> np.ndarray:
    return np.array(poly.exterior.coords[:-1])


def _rect(u, n, origin, along0, along1, off0, off1):
    """Rectangle in the (u, n) frame: along∈[along0,along1], off∈[off0,off1]."""
    c = [(along0, off0), (along1, off0), (along1, off1), (along0, off1)]
    return np.array([origin + u * a + n * o for a, o in c])


def _tab_spans(lo, hi, width, gap):
    """Evenly spaced tab spans (a, b) centred in [lo, hi]."""
    room = hi - lo
    if room < width:
        return []
    count = max(1, int((room + gap) // (width + gap)))
    pitch_total = count * width + (count - 1) * gap
    start = lo + (room - pitch_total) / 2.0
    return [(start + i * (width + gap), start + i * (width + gap) + width)
            for i in range(count)]


def build_separate_pattern(fp: FlatPattern, thickness: float, sp: SeparateParams):
    """Return (new FlatPattern with disjoint panels and no folds, warnings)."""
    t = thickness
    warnings = []
    polys = {p.fid: Polygon(p.poly) for p in fp.panels}
    holes = {p.fid: [np.asarray(h) for h in p.holes] for p in fp.panels}
    roles = {p.fid: p.role for p in fp.panels}
    shapes = dict(polys)  # working copies (tab panels get edited)
    slots = {fid: [] for fid in polys}

    for fold in fp.folds:
        a, b = fold.panel_a, fold.panel_b
        # floor takes slots; between two walls the deeper (panel_b) takes tabs
        if roles.get(b) == "floor":
            a, b = b, a
        p0, p1 = np.asarray(fold.p0, float), np.asarray(fold.p1, float)
        length = np.linalg.norm(p1 - p0)
        if length < 1e-6:
            continue
        u = (p1 - p0) / length
        n = np.array([-u[1], u[0]])
        mid = (p0 + p1) / 2.0
        # n points from B (tab panel) toward A (slot panel)
        if (np.asarray(polys[b].centroid.coords[0]) - mid) @ n > 0:
            n = -n
        d = float(n @ p0)

        # retract B's joint edge by t: clip to n·x <= d - t
        big = 1e5
        keep = Polygon([p0 + u * big - n * t, p0 - u * big - n * t,
                        p0 - u * big - n * big, p0 + u * big - n * big])
        clipped = shapes[b].buffer(0).intersection(keep)
        if clipped.geom_type != "Polygon":
            pieces = [g for g in getattr(clipped, "geoms", []) if g.geom_type == "Polygon"]
            if not pieces:
                warnings.append(f"panel #{b} vanished retracting joint with #{a}")
                continue
            clipped = max(pieces, key=lambda g: g.area)
        # extent of the retracted edge along u
        on_edge = [c for c in clipped.exterior.coords
                   if abs(n @ np.asarray(c) - (d - t)) < 1e-6]
        if len(on_edge) < 2:
            warnings.append(f"no retracted edge on #{b} for joint with #{a}")
            continue
        along = [float(u @ np.asarray(c)) for c in on_edge]
        lo, hi = min(along), max(along)
        spans = _tab_spans(lo, hi, sp.joint_tab_width_mm, sp.joint_tab_gap_mm)
        if not spans:
            warnings.append(f"joint #{a}/#{b} too short ({hi - lo:.1f} mm) for a tab")
            continue

        depth = t * sp.joint_tab_depth_factor
        shape = clipped
        for s0, s1 in spans:
            dt = sp.joint_dovetail_mm
            if dt > 0:   # symmetric flare toward the tip
                c = [(s0, d - t - 0.01), (s1, d - t - 0.01),
                     (s1 + dt, d - t + depth), (s0 - dt, d - t + depth)]
                tab = Polygon([u * a + n * o for a, o in c])
            else:
                tab = Polygon(_rect(u, n, np.zeros(2), s0, s1, d - t - 0.01, d - t + depth))
            shape = shape.union(tab)
        shapes[b] = shape

        # matching slots in A, inset from A's edge on A's side (+n from the fold)
        centre = d + sp.joint_slot_inset_factor * t
        half_w = t / 2.0 + sp.joint_slot_clearance_mm / 2.0
        for s0, s1 in spans:
            ext = sp.joint_slot_clearance_mm / 2.0
            ring = _rect(u, n, np.zeros(2), s0 - ext, s1 + ext, centre - half_w, centre + half_w)
            slot = Polygon(ring)
            if not polys[a].buffer(1e-6).contains(slot):
                warnings.append(f"slot for joint #{b}→#{a} falls outside #{a}; skipped")
                continue
            slots[a].append(ring)

    # ---- layout: shelf-pack the pieces ------------------------------------
    items = []
    for p in fp.panels:
        shape = shapes[p.fid]
        if shape.geom_type != "Polygon":
            shape = max(shape.geoms, key=lambda g: g.area)
        items.append((p, shape))
    items.sort(key=lambda it: -(it[1].bounds[3] - it[1].bounds[1]))

    gap = sp.layout_gap_mm
    x = y = row_h = 0.0
    out = FlatPattern(warnings=list(fp.warnings or []), shell_face_ids=fp.shell_face_ids,
                      root_fid=fp.root_fid, frame=fp.frame)
    for p, shape in items:
        x0, y0, x1, y1 = shape.bounds
        w, h = x1 - x0, y1 - y0
        if x > 0 and x + w > sp.layout_sheet_width_mm:
            x, y, row_h = 0.0, y + row_h + gap, 0.0
        dx, dy = x - x0, y - y0
        ring = np.array(shape.exterior.coords[:-1]) + [dx, dy]
        hole_rings = [np.asarray(r) + [dx, dy] for r in holes[p.fid] + slots[p.fid]]
        out.panels.append(Panel2D(p.fid, p.role, ring, np.array(Polygon(ring).centroid.coords[0]), hole_rings))
        x += w + gap
        row_h = max(row_h, h)
    return out, warnings
