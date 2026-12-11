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

import json
import threading
from dataclasses import dataclass, asdict, field, fields

import numpy as np
from shapely.geometry import LineString, Polygon
from shapely.ops import unary_union

import sys

from binflatten.unfold import (FlatPattern, Panel2D, _unit, _apply, _subtract_strip,
                               _merged_shared_edge, _face_wedge_deg, _largest_piece)


@dataclass
class SeparateParams:
    separate_panels: bool = False       # master switch
    joint_tab_width_mm: float = 10.0
    joint_tab_gap_mm: float = 40.0      # target gap between tabs (sets the count)
    joint_tab_depth_factor: float = 1.0  # tab length, ×thickness
    joint_slot_inset_factor: float = 1.5  # slot centre from A's edge, ×thickness
    joint_slot_clearance_mm: float = 0.2
    # Extra material between each slot and its panel's edge (mm). The slot
    # keeps the position the wall needs, so the slotted panel GROWS outward by
    # this much along the joint edge instead.
    joint_slot_edge_margin_mm: float = 0.0
    # Tip flare per side, applied to BOTH the fold-joint tabs and the corner
    # seam tabs so every tab on a panel has the same shape. 0 = straight.
    joint_dovetail_mm: float = 0.0
    layout_align_to_bed: bool = True    # rotate each panel square to the bed
    layout_gap_mm: float = 5.0          # spacing between panels on the sheet
    layout_sheet_width_mm: float = 600.0  # shelf-pack rows wrap at this width
    # Combined bins: merge the bins' coplanar front walls into one piece that
    # takes slots for the dividers' tabs (off = one front wall per bin).
    combine_front: bool = True
    # Manual placement, set by the UI's layout editor: JSON
    # {"<panel id>": {"rot": degrees clockwise (on top of the bed alignment),
    #                 "cx": x, "cy": y}}  — cx/cy pin the panel's bounding-box
    # centre on the sheet; panels without a pin are shelf-packed.
    panel_layout: str = "{}"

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
            elif k == "panel_layout":
                clean[k] = str(v) or "{}"
            else:
                clean[k] = float(v)
        return cls(**clean)


@dataclass
class JointOpts:
    """Per-bin tweaks used when several bins share a floor (see build_multi_pattern).
    phase:        divider wall fid -> 0/1. Joints whose SLOT panel is that wall
                  use every other tab of a double-density comb, so the two bins'
                  front walls never claim the same slot; the divider is centred
                  on the boundary, so tabs only need to retract/trim t/2 to meet it.
    skip_floor:   duplicate divider copies that are dropped: no floor joint.
    centre_floor: the kept divider: its floor slots sit ON the joint line."""
    phase: dict = field(default_factory=dict)
    skip_floor: set = field(default_factory=set)
    centre_floor: set = field(default_factory=set)
    # frozenset({fid, fid}) joints not to make here (the merged front wall
    # and the dividers are joined afterwards instead)
    skip_pairs: set = field(default_factory=set)


def _spans_for(lo, hi, sp, phase=None):
    """Tab spans in [lo, hi]; with a phase, every other span of a comb twice as
    dense (so each side of a divider keeps roughly the normal pitch)."""
    if phase is None:
        return _tab_spans(lo, hi, sp.joint_tab_width_mm, sp.joint_tab_gap_mm)
    gap = max((sp.joint_tab_gap_mm - sp.joint_tab_width_mm) / 2.0, 2.0)
    return _tab_spans(lo, hi, sp.joint_tab_width_mm, gap)[phase::2]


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


def _edge_extension(shape: Polygon, p0, u, out, m, tol=1e-3):
    """Quad to union onto `shape` so its straight edge along the line through
    p0 (direction u) moves `out` (unit, away from the shape) by m. The
    neighbouring edges are extended along their own direction so the corners
    stay tidy. None if the shape has no edge on that line."""
    if m <= 0:
        return None
    pts = np.array(shape.exterior.coords[:-1])
    off = (pts - p0) @ out
    on = [i for i in range(len(pts)) if abs(off[i]) < tol]
    if len(on) < 2:
        return None
    along = (pts - p0) @ u
    i0 = min(on, key=lambda i: along[i])
    i1 = max(on, key=lambda i: along[i])

    def moved(i):
        n = len(pts)
        for j in ((i - 1) % n, (i + 1) % n):
            if off[j] < -tol:                      # neighbour on the panel side
                w = (pts[j] - pts[i])
                w = w / np.linalg.norm(w)
                k = -float(out @ w)               # how fast w climbs toward `out`
                if k > 0.2:
                    return pts[i] - w * (m / k)
        return pts[i] + out * m

    # start the strip a hair inside the panel so the union is one piece
    # (an exactly shared edge can leave a float-sized gap -> MultiPolygon)
    lap = 0.02 * out
    return Polygon([pts[i0] - lap, pts[i1] - lap, moved(i1), moved(i0)])


def _align_angle(shape: Polygon) -> float:
    """Rotation (radians) that makes the shape's minimum-area bounding
    rectangle axis-parallel, long side along x."""
    rect = np.array(shape.minimum_rotated_rectangle.exterior.coords)
    e0, e1 = rect[1] - rect[0], rect[2] - rect[1]
    e = e0 if np.linalg.norm(e0) >= np.linalg.norm(e1) else e1
    return -float(np.arctan2(e[1], e[0]))


def _rot(pts, ang, about):
    c, s = np.cos(ang), np.sin(ang)
    return (np.asarray(pts, float) - about) @ np.array([[c, s], [-s, c]]) + about


def build_separate_pattern(fp: FlatPattern, thickness: float, sp: SeparateParams):
    """Return (new FlatPattern with disjoint panels and no folds, warnings)."""
    items, warnings = _joint_pass(fp, thickness, sp)
    out, more = _layout(fp, items, sp)
    return out, warnings + more


def _joint_pass(fp: FlatPattern, thickness: float, sp: SeparateParams,
                opts: JointOpts | None = None):
    """Turn every fold into a tab/slot joint. Returns ([(fid, role, shape,
    hole_rings)], warnings) — panels still in the unfold's own 2D frame."""
    opts = opts or JointOpts()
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
        if roles.get(a) == "floor" and b in opts.skip_floor:
            continue
        if frozenset((a, b)) in opts.skip_pairs:
            continue
        phase = opts.phase.get(a)
        centred = roles.get(a) == "floor" and b in opts.centre_floor
        # how far B's edge pulls back to meet A: a full thickness when A's
        # slab lies behind the joint line, half when A is a centred divider
        r = t / 2.0 if phase is not None else t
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

        # retract B's joint edge by r: clip to n·x <= d - r
        big = 1e5
        keep = Polygon([p0 + u * big - n * r, p0 - u * big - n * r,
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
                   if abs(n @ np.asarray(c) - (d - r)) < 1e-6]
        if len(on_edge) < 2:
            warnings.append(f"no retracted edge on #{b} for joint with #{a}")
            continue
        along = [float(u @ np.asarray(c)) for c in on_edge]
        lo, hi = min(along), max(along)
        # only where the slot panel's edge exists too (keeps the comb symmetric)
        apts = np.array(polys[a].exterior.coords[:-1])
        a_on = [float(u @ c) for c in apts if abs(float(n @ c) - d) < 1e-3]
        if len(a_on) >= 2:
            lo, hi = max(lo, min(a_on)), min(hi, max(a_on))
        spans = _spans_for(lo, hi, sp, phase)
        if not spans:
            warnings.append(f"joint #{a}/#{b} too short ({hi - lo:.1f} mm) for a tab")
            continue

        # matching slots in A, inset from A's edge on A's side (+n from the
        # fold). A tab whose slot would not fit inside A is dropped with it.
        # (a centred divider stands ON the line, so its slot does too)
        centre = d if centred else d + sp.joint_slot_inset_factor * t
        half_w = t / 2.0 + sp.joint_slot_clearance_mm / 2.0
        ext = sp.joint_slot_clearance_mm / 2.0
        # grow A outward at the joint edge by the requested edge margin
        grown = polys[a]
        grow = None if centred else _edge_extension(
            polys[a], p0, u, -n, sp.joint_slot_edge_margin_mm)
        if grow is not None and grow.is_valid:
            grown = polys[a].union(grow)
        fitted = []
        for s0, s1 in spans:
            ring = _rect(u, n, np.zeros(2), s0 - ext, s1 + ext, centre - half_w, centre + half_w)
            # a centred slot straddles this floor's edge; the neighbouring
            # bin's floor supplies the other half once the floors are merged
            if centred or grown.buffer(1e-6).contains(Polygon(ring)):
                fitted.append((s0, s1, ring))
            else:
                warnings.append(f"joint #{b}→#{a}: tab at {s0 - lo:.0f} mm dropped "
                                f"(its slot falls outside #{a})")
        if not fitted:
            continue
        if grown is not polys[a]:
            shapes[a] = shapes[a].union(grow)

        depth = t * sp.joint_tab_depth_factor
        dt = sp.joint_dovetail_mm
        shape = clipped
        for s0, s1, ring in fitted:
            if dt > 0:   # symmetric flare toward the tip
                c = [(s0, d - r - 0.01), (s1, d - r - 0.01),
                     (s1 + dt, d - r + depth), (s0 - dt, d - r + depth)]
                tab = Polygon([u * a_ + n * o for a_, o in c])
            else:
                tab = Polygon(_rect(u, n, np.zeros(2), s0, s1, d - r - 0.01, d - r + depth))
            shape = shape.union(tab)
            slots[a].append(ring)
        shapes[b] = shape

    items = []
    for p in fp.panels:
        shape = shapes[p.fid]
        if shape.geom_type != "Polygon":
            shape = max(shape.geoms, key=lambda g: g.area)
        items.append((p.fid, p.role, shape, holes[p.fid] + slots[p.fid]))
    return items, warnings


def _layout(fp: FlatPattern, items, sp: SeparateParams):
    """Rotate (bed alignment + the user's extra angle) and place every piece:
    pinned ones at their pinned centre, the rest shelf-packed. `items` is
    [(fid, role, shape, hole_rings)]. Returns (FlatPattern, warnings)."""
    warnings = []

    try:
        manual = json.loads(sp.panel_layout or "{}")
        if not isinstance(manual, dict):
            manual = {}
    except ValueError:
        manual = {}

    out = FlatPattern(warnings=list(fp.warnings or []), shell_face_ids=fp.shell_face_ids,
                      root_fid=fp.root_fid, frame=fp.frame)
    placed = []     # (panel, ring, holes, user_rot, pinned (cx, cy) or None)
    for fid, role, shape, rings in items:
        p = Panel2D(fid, role, np.zeros((0, 2)), np.zeros(2))
        m = manual.get(str(fid)) or {}
        user_rot = float(m.get("rot", 0.0) or 0.0)
        ring_pts = np.array(shape.exterior.coords[:-1])
        hole_pts = [np.asarray(r) for r in rings]
        ang = _align_angle(shape) if sp.layout_align_to_bed else 0.0
        # user rotation is clockwise on screen (y down); _rot's sign is the
        # opposite, hence the minus
        ang -= np.radians(user_rot)
        if ang:
            about = np.array(shape.centroid.coords[0])
            ring_pts = _rot(ring_pts, ang, about)
            hole_pts = [_rot(r, ang, about) for r in hole_pts]
        pin = (float(m["cx"]), float(m["cy"])) if "cx" in m and "cy" in m else None
        placed.append((p, ring_pts, hole_pts, user_rot, pin))

    gap = sp.layout_gap_mm
    x = y = row_h = 0.0
    # tallest first, so shelf rows pack tightly
    for p, ring_pts, hole_pts, user_rot, pin in sorted(
            placed, key=lambda it: -float(np.ptp(it[1][:, 1]))):
        x0, y0 = ring_pts.min(0)
        x1, y1 = ring_pts.max(0)
        w, h = x1 - x0, y1 - y0
        if pin is not None:
            # pinned bounding-box centre; keep the piece on the sheet (x, y >= 0)
            nx, ny = max(pin[0] - w / 2.0, 0.0), max(pin[1] - h / 2.0, 0.0)
            dx, dy = nx - x0, ny - y0
        else:
            if x > 0 and x + w > sp.layout_sheet_width_mm:
                x, y, row_h = 0.0, y + row_h + gap, 0.0
            dx, dy = x - x0, y - y0
            x += w + gap
            row_h = max(row_h, h)
        ring = ring_pts + [dx, dy]
        hole_rings = [r + [dx, dy] for r in hole_pts]
        pan = Panel2D(p.fid, p.role, ring, np.array(Polygon(ring).centroid.coords[0]), hole_rings)
        pan.user_rot = user_rot
        out.panels.append(pan)

    # panels dragged on top of each other would cut through one another
    shapes_out = [(q.fid, Polygon(q.poly)) for q in out.panels]
    for i, (fa, pa) in enumerate(shapes_out):
        for fb, pb in shapes_out[i + 1:]:
            if pa.intersection(pb).area > 0.5:
                warnings.append(f"panels #{fa} and #{fb} overlap on the sheet")
    return out, warnings




# --------------------------------------------------------------------------- #
# corner-seam tabs                                                              #
# --------------------------------------------------------------------------- #

def _make_seam_step(sp: SeparateParams, opts: JointOpts | None = None, capture=None):
    """Replacement for the engine's `_add_seam_tabs` (same signature). Same
    seam discovery, trim, tab and slot construction, but the tabs use this
    mode's joint settings and are centred on the free edge's real extent (the
    engine spaces them at k/(n+1) of the CAD seam, which is off-centre on the
    trimmed trapezoid walls)."""
    opts = opts or JointOpts()

    def step(fp, model, byid, s, params, transforms, to2d, off2d):
        if capture is not None:                 # 3D -> 2D maps, for shared floors
            capture.update(transforms=transforms, to2d=to2d, off2d=off2d)
        t = params.material_thickness_mm
        if t <= 0:
            return
        panels = {p.fid: p for p in fp.panels}
        joined = {(f.panel_a, f.panel_b) for f in fp.folds}
        joined |= {(b, a) for (a, b) in joined}
        depth = {fp.root_fid: 0}
        for f in fp.folds:
            depth[f.panel_b] = depth.get(f.panel_a, 0) + 1

        def map2(fid, P3):
            X = _apply(transforms[fid], np.atleast_2d(P3))
            return to2d(X)[0] + off2d[fid]

        fids = sorted(panels)
        for i, a in enumerate(fids):
            for b in fids[i + 1:]:
                if (a, b) in joined or fp.root_fid in (a, b):
                    continue
                if frozenset((a, b)) in opts.skip_pairs:
                    continue
                seam = _merged_shared_edge(model, byid[a], byid[b])
                if seam is None:
                    continue
                E0, E1 = seam[0] * s, seam[1] * s
                wedge = _face_wedge_deg(byid[a], byid[b], seam[0], seam[1])
                tab_fid, slot_fid = ((a, b) if depth.get(a, 99) >= depth.get(b, 99)
                                     else (b, a))

                pt = panels[tab_fid]
                A0, A1 = map2(tab_fid, E0), map2(tab_fid, E1)
                u = _unit(A1 - A0)
                nrm = np.array([-u[1], u[0]])
                if np.dot(pt.centroid - (A0 + A1) / 2, nrm) > 0:
                    nrm = -nrm
                phase = opts.phase.get(slot_fid)
                trim = (params.seam_edge_trim_factor * t /
                        max(np.sin(np.radians(wedge)), 0.2))
                if phase is not None:           # centred divider: meet it at t/2
                    trim /= 2.0
                if trim > 0:
                    trimmed = _subtract_strip(pt.poly, A0, A1, nrm, trim, ext=0.05)
                    if trimmed is not None and len(trimmed) >= 3:
                        pt.poly = trimmed
                        pt.centroid = trimmed.mean(0)

                # tab positions: centred on where the trimmed edge really is
                line = float(nrm @ (A0 - nrm * trim))
                on_edge = [float(u @ (p - A0)) for p in pt.poly
                           if abs(float(nrm @ p) - line) < 1e-3]
                if len(on_edge) < 2:
                    continue
                lo, hi = min(on_edge), max(on_edge)
                ps0 = panels[slot_fid]
                S0, S1 = map2(slot_fid, E0), map2(slot_fid, E1)
                sv = _unit(S1 - S0)
                sn = np.array([-sv[1], sv[0]])
                s_on = [float(sv @ (q - S0)) for q in ps0.poly
                        if abs(float(sn @ (q - S0))) < 0.05]
                if len(s_on) >= 2:
                    lo, hi = max(lo, min(s_on)), min(hi, max(s_on))
                spans = _spans_for(lo, hi, sp, phase)
                if not spans:
                    continue

                tab_d = sp.joint_tab_depth_factor * t
                dt = max(0.0, sp.joint_dovetail_mm)
                shape = Polygon(pt.poly, pt.holes).buffer(0)
                for l0, l1 in spans:
                    p0, p1 = A0 + u * l0 - nrm * trim, A0 + u * l1 - nrm * trim
                    shape = shape.union(Polygon([
                        p0 - nrm * 0.2, p1 - nrm * 0.2,
                        p1 + u * dt + nrm * tab_d, p0 - u * dt + nrm * tab_d]))
                shape = _largest_piece(shape)
                pt.poly = np.array(shape.exterior.coords[:-1])
                pt.holes = [np.array(r.coords[:-1]) for r in shape.interiors]
                pt.centroid = pt.poly.mean(0)

                # matching slots, at the same distances along the seam
                ps = panels[slot_fid]
                B0, B1 = map2(slot_fid, E0), map2(slot_fid, E1)
                v = _unit(B1 - B0)
                bn = np.array([-v[1], v[0]])
                if np.dot(ps.centroid - (B0 + B1) / 2, bn) < 0:
                    bn = -bn
                sd = t + sp.joint_slot_clearance_mm
                inset = sp.joint_slot_inset_factor * t
                ext = sp.joint_slot_clearance_mm / 2.0
                shape = Polygon(ps.poly, ps.holes).buffer(0)
                grow = _edge_extension(shape, B0, v, -bn,
                                       sp.joint_slot_edge_margin_mm, tol=0.05)
                if grow is not None and grow.is_valid:
                    shape = shape.union(grow)
                for l0, l1 in spans:
                    c0 = B0 + v * (l0 - ext) + bn * inset
                    c1 = B0 + v * (l1 + ext) + bn * inset
                    shape = shape.difference(Polygon([
                        c0 - bn * sd / 2, c1 - bn * sd / 2,
                        c1 + bn * sd / 2, c0 + bn * sd / 2]))
                shape = _largest_piece(shape)
                ps.poly = np.array(shape.exterior.coords[:-1])
                ps.holes = [np.array(r.coords[:-1]) for r in shape.interiors]
                ps.centroid = ps.poly.mean(0)
    return step


# binflatten/__init__ re-exports the unfold *function* over the submodule name
_unfold = sys.modules["binflatten.unfold"]
_UNFOLD_LOCK = threading.Lock()


def unfold_with_seams(model, params, sp: SeparateParams, opts: JointOpts | None = None):
    """Engine unfold with the seam-tab step swapped for this mode's. The result
    carries `map3to2(fid, X)`: CAD points (mm) -> that panel's final 2D."""
    cap = {}
    with _UNFOLD_LOCK:
        original = _unfold._add_seam_tabs
        _unfold._add_seam_tabs = _make_seam_step(sp, opts, cap)
        try:
            fp = _unfold.unfold(model, params)
        finally:
            _unfold._add_seam_tabs = original
    if cap:
        shift = np.asarray(fp.frame.get("shift", np.zeros(2)))

        def map3to2(fid, X):
            X = np.atleast_2d(np.asarray(X, float))
            return (np.atleast_2d(cap["to2d"](_apply(cap["transforms"][fid], X)))
                    + cap["off2d"][fid] + shift)
        fp.map3to2 = map3to2
    return fp


# --------------------------------------------------------------------------- #
# several bins on one shared floor                                              #
# --------------------------------------------------------------------------- #
# The built-in bins are exported in machine coordinates: neighbouring bins'
# floors are coplanar and butt edge to edge, and their touching side walls lie
# on the same plane. So a multi-compartment bin is the bins' floors merged into
# one piece, with each back-to-back wall pair replaced by ONE divider centred
# on the shared plane. Every other wall stays its own piece.

def _face_poly3(model, fid):
    f = next(f for f in model.faces if f.fid == fid)
    return np.asarray(f.outer, float) * model.unit_scale_to_mm


def _plane(P):
    n = np.cross(P[1] - P[0], P[2] - P[0])
    for i in range(3, len(P)):              # first non-degenerate triple
        if np.linalg.norm(n) > 1e-6:
            break
        n = np.cross(P[i - 1] - P[0], P[i] - P[0])
    n = n / np.linalg.norm(n)
    return n, float(n @ P[0])


def _same_plane(P, Q, tol=0.05):
    n, d = _plane(P)
    m, e = _plane(Q)
    dot = float(n @ m)
    return abs(dot) >= 0.9999 and abs(d - np.sign(dot) * e) <= tol


def _same_wall(P, Q, tol=0.05):
    """Do two CAD faces lie on one plane and largely cover each other?"""
    n, d = _plane(P)
    m, e = _plane(Q)
    dot = float(n @ m)
    if abs(dot) < 0.9999 or abs(d - np.sign(dot) * e) > tol:
        return False
    u = _unit(P[1] - P[0])
    v = np.cross(n, u)
    a = Polygon(np.column_stack([P @ u, P @ v])).buffer(0)
    b = Polygon(np.column_stack([Q @ u, Q @ v])).buffer(0)
    return a.intersection(b).area > 0.5 * min(a.area, b.area)


def _fit_2d(P, Q):
    """Orthogonal map (rotation, or reflection when the two 2D frames are
    mirrored) taking points P onto Q. Returns (f, max residual)."""
    pc, qc = P.mean(0), Q.mean(0)
    U, _, Vt = np.linalg.svd((P - pc).T @ (Q - qc))
    best = None
    for flip in (1.0, -1.0):
        D = np.diag([1.0, flip])
        R = Vt.T @ D @ U.T
        err = float(np.abs((P - pc) @ R.T + qc - Q).max())
        if best is None or err < best[1]:
            best = (R, err)
    R, err = best
    return (lambda X: (np.asarray(X, float) - pc) @ R.T + qc), err


def build_multi_pattern(models, names, params, sp: SeparateParams):
    """Several bins -> one shared floor + all walls as separate pieces, with
    shared dividers. Returns (FlatPattern, warnings)."""
    t = params.material_thickness_mm
    warnings = []

    # pass 1: which panels each bin has, and which walls two bins share
    first = [unfold_with_seams(m, params, sp) for m in models]
    walls = [[(q.fid, _face_poly3(models[k], q.fid)) for q in first[k].panels
              if q.role == "wall"] for k in range(len(models))]
    owner_of = {}                           # (j, fid) -> (k, fid) it duplicates
    for k in range(len(models)):
        for j in range(k + 1, len(models)):
            for fa, P in walls[k]:
                for fb, Q in walls[j]:
                    if (j, fb) not in owner_of and (k, fa) not in owner_of \
                            and _same_wall(P, Q):
                        owner_of[(j, fb)] = (k, fa)
    if not owner_of and len(models) > 1:
        warnings.append("no shared walls found between the bins — are they "
                        "exported in the same machine coordinates?")

    # front walls: one per bin, all on one plane (they meet on the dividers)
    dividers = set(owner_of) | set(owner_of.values())
    fronts = None
    if len(models) == 1:
        # a single bin: its front is the wall hinged off a side wall (not the
        # floor) — it takes slots, the side walls tab into it
        fp0 = first[0]
        hinged = {f.panel_b: f.panel_a for f in fp0.folds}
        ff = next((q.fid for q in fp0.panels if q.role == "wall"
                   and hinged.get(q.fid) not in (None, fp0.root_fid)), None)
        if ff is not None:
            fronts = [(0, ff)]
    elif sp.combine_front and owner_of:
        for fa, P in walls[0]:
            if (0, fa) in dividers:
                continue
            group = [(0, fa)]
            for j in range(1, len(models)):
                hit = next((fb for fb, Q in walls[j]
                            if (j, fb) not in dividers and _same_plane(P, Q)), None)
                if hit is None:
                    break
                group.append((j, hit))
            if len(group) == len(models):
                fronts = group
                break

    opts = [JointOpts() for _ in models]
    if fronts:
        # every wall joins the merged front afterwards (walls tab into the
        # front), so no per-bin joints with the front walls at all
        for k, ff in fronts:
            for w, _ in walls[k]:
                if w != ff:
                    opts[k].skip_pairs.add(frozenset((ff, w)))
    for (j, fb), (k, fa) in owner_of.items():
        opts[k].phase[fa] = 0
        opts[k].centre_floor.add(fa)
        opts[j].phase[fb] = 1
        opts[j].skip_floor.add(fb)

    # pass 2: joints per bin, with the divider rules
    fps, items = [], []
    for k, m in enumerate(models):
        fp = unfold_with_seams(m, params, sp, opts[k])
        it, w = _joint_pass(fp, t, sp, opts[k])
        warnings += [f"{names[k]}: {x}" for x in w + (fp.warnings or [])]
        fps.append(fp)
        items.append({fid: (role, shape, rings) for fid, role, shape, rings in it})

    def floor_of(k):
        return next(q.fid for q in fps[k].panels if q.role == "floor")

    # merged floor, in bin 0's floor frame
    f0 = floor_of(0)
    floors, floor_rings = [], []
    for k in range(len(models)):
        fk = floor_of(k)
        P3 = _face_poly3(models[k], fk)
        T, err = _fit_2d(fps[k].map3to2(fk, P3), fps[0].map3to2(f0, P3))
        if err > 0.05:
            warnings.append(f"{names[k]}: floor is not coplanar with "
                            f"{names[0]}'s (fit error {err:.2f} mm)")
        _, shape, rings = items[k][fk]
        floors.append(Polygon(T(np.asarray(shape.exterior.coords))).buffer(0))
        floor_rings += [T(r) for r in rings]
    weld = 1e-3
    floor = unary_union(floors).buffer(weld, join_style=2).buffer(-weld, join_style=2)
    if floor.geom_type != "Polygon":
        warnings.append("the bins' floors do not touch — kept the largest piece")
        floor = max(floor.geoms, key=lambda g: g.area)

    # dividers: the kept copy also gets the slots cut into the dropped copy
    # (they hold the neighbouring bin's front-wall tabs)
    for (j, fb), (k, fa) in owner_of.items():
        P3 = _face_poly3(models[k], fa)
        T, err = _fit_2d(fps[j].map3to2(fb, P3), fps[k].map3to2(fa, P3))
        role, shape, rings = items[k][fa]
        extra = [T(r) for r in items[j][fb][2]]
        for r in extra:
            if any(Polygon(r).intersection(Polygon(o)).area > 1e-3 for o in rings):
                warnings.append(f"divider #{fa}: slots from both bins collide")
                break
        items[k][fa] = ("divider", shape, rings + extra)

    front = None
    if fronts:
        # walls meeting the front: kept dividers (centred on their line) and
        # the outer side walls (at the corners)
        kept = set(owner_of.values())
        nF, dF = _plane(_face_poly3(models[fronts[0][0]], fronts[0][1]))
        meets = []
        for k in range(len(models)):
            for w, P in walls[k]:
                if (k, w) in fronts or (k, w) in owner_of:
                    continue
                if int((np.abs(P @ nF - dF) < 0.05).sum()) >= 2:
                    meets.append((k, w, (k, w) in kept))
        inside = [_face_poly3(models[k], floor_of(k)).mean(0) for k in range(len(models))]
        front, w = _merge_fronts(models, fps, items, fronts, meets, inside, t, sp)
        warnings += w

    pid = lambda k, fid: fid if k == 0 else fid + 10000 * k
    merged = [(f0, "floor", floor, floor_rings)]
    if front is not None:
        merged.append((pid(*fronts[0]), "front", front[0], front[1]))
    for k in range(len(models)):
        for fid, (role, shape, rings) in items[k].items():
            if role == "floor" or (k, fid) in owner_of:
                continue
            if front is not None and (k, fid) in fronts:
                continue
            merged.append((pid(k, fid), role, shape, rings))
    out, more = _layout(fps[0], merged, sp)
    return out, warnings + more


def _corner_joint(t, e, m, xf, w, nw, offsets):
    """Cross-section of a wall meeting the front, in the plane perpendicular
    to their shared edge e. Frame: x along the front into the piece (xf), y
    along the front's outward normal (m), origin on the CAD corner line; the
    front's material is y in [-t, 0]. The wall leaves the corner along w (its
    plane, away from the edge); its faces sit at `offsets` along nw (outer
    face 0 and inner face t, or ±t/2 for a centred divider). Because the cut
    edge is square to the sheet, the two faces reach different depths at an
    angled corner. Returns (r, depth, xa, xb): how far to pull the edge back
    so NEITHER face enters the front, the tab length that keeps every face
    behind the front's outside, and the x-span the tab occupies inside the
    front (the slot it needs)."""
    wy, wx = float(w @ m), float(w @ xf)
    ny, nx = float(nw @ m), float(nw @ xf)
    if wy > -0.2:                              # nearly parallel to the front
        wy = -0.2
    r = max((t + o * ny) / -wy for o in offsets)
    depth = r - max(o * ny for o in offsets) / -wy
    xs = []
    for o in offsets:
        for y in (-t, 0.0):
            sd = (y - o * ny) / wy
            xs.append(sd * wx + o * nx)
    return r, depth, min(xs), max(xs)


def _merge_fronts(models, fps, items, fronts, meets, inside, t, sp):
    """Union the bins' front walls (in the first one's 2D frame) into one
    piece that only takes SLOTS, and give every wall meeting it TABS through
    it. `meets` is [(bin, wall fid, centred)]: a divider (centred on its CAD
    plane) gets slots on its line; an outer wall's slot is centred
    `joint_slot_inset_factor * t` inside the front's end. The tab, pull-back
    and slot come from the real corner cross-section (_corner_joint), so the
    angled walls neither push the front out nor bind in the slot. `inside`
    holds a point inside each bin. Edits items' walls in place. Returns
    ((shape, rings) or None, warnings)."""
    warnings = []
    k0, f0 = fronts[0]
    shapes, rings = [], []
    for k, ff in fronts:
        P3 = _face_poly3(models[k], ff)
        T, err = _fit_2d(fps[k].map3to2(ff, P3), fps[k0].map3to2(f0, P3))
        _, shape, rs = items[k][ff]
        shapes.append(Polygon(T(np.asarray(shape.exterior.coords))).buffer(0))
        rings += [T(r) for r in rs]
    weld = 1e-3
    front = unary_union(shapes).buffer(weld, join_style=2).buffer(-weld, join_style=2)
    if front.geom_type != "Polygon":
        warnings.append("front walls do not meet on the dividers — kept them separate")
        return None, warnings
    fc = np.asarray(front.centroid.coords[0])
    front3 = np.vstack([_face_poly3(models[k], ff) for k, ff in fronts])
    fc3 = front3.mean(0)

    nF, dF = _plane(_face_poly3(models[k0], f0))
    dt = sp.joint_dovetail_mm
    clr = sp.joint_slot_clearance_mm
    ext = clr / 2.0
    for k, fa, centred in sorted(meets):
        # the wall's front edge, in 3D: its vertices on the front plane
        D3 = _face_poly3(models[k], fa)
        on = D3[np.abs(D3 @ nF - dF) < 0.05]
        if len(on) < 2:
            continue
        axis = _unit(on[-1] - on[0])
        E0, E1 = on[np.argmin(on @ axis)], on[np.argmax(on @ axis)]
        D0, D1 = fps[k].map3to2(fa, [E0, E1])
        F0, F1 = fps[k0].map3to2(f0, [E0, E1])

        # corner cross-section, in 3D
        e = _unit(E1 - E0)
        m = nF if (inside[k] - E0) @ nF < 0 else -nF       # front: outward
        xf = fc3 - E0
        xf = _unit(xf - (xf @ e) * e - (xf @ m) * m)        # along the front, inward
        wv = D3.mean(0) - E0
        nW, _ = _plane(D3)
        wv = _unit(wv - (wv @ e) * e - (wv @ nW) * nW)      # along the wall, away
        nw = nW if (inside[k] - E0) @ nW > 0 else -nW       # wall slab side
        offsets = (-t / 2.0, t / 2.0) if centred else (0.0, t)
        r, depth, xa, xb = _corner_joint(t, e, m, xf, wv, nw, offsets)
        depth *= sp.joint_tab_depth_factor
        # slot position across the front: a divider stays on its line; an
        # outer wall moves in so its slot is centred at the inset
        shift = 0.0 if centred else sp.joint_slot_inset_factor * t - (xa + xb) / 2.0

        # wall: retract the front edge by r
        role, shape, drings = items[k][fa]
        u = _unit(D1 - D0)
        n = np.array([-u[1], u[0]])
        if (np.asarray(shape.centroid.coords[0]) - (D0 + D1) / 2) @ n > 0:
            n = -n                              # +n points out of the wall
        d = float(n @ D0)
        big = 1e5
        keep = Polygon([D0 + u * big - n * r, D0 - u * big - n * r,
                        D0 - u * big - n * big, D0 + u * big - n * big])
        clipped = _largest_piece(shape.buffer(0).intersection(keep))
        if clipped is None:
            warnings.append(f"wall #{fa} vanished retracting its front edge")
            continue
        along = [float(u @ (np.asarray(c) - D0)) for c in clipped.exterior.coords
                 if abs(float(n @ np.asarray(c)) - (d - r)) < 1e-6]
        if len(along) < 2:
            continue
        lo, hi = min(along), max(along)
        # ... only where the front piece exists along that line (its bottom
        # edge stops above the floor)
        uF = _unit(F1 - F0)
        nF2 = np.array([-uF[1], uF[0]])
        if (fc - F0) @ nF2 < 0:
            nF2 = -nF2                          # into the front piece (= xf)
        cover = LineString([F0 - uF * 1e3, F1 + uF * 1e3]).intersection(
            front.buffer(-1e-4))
        pts = np.asarray([c for g in getattr(cover, "geoms", [cover]) for c in g.coords])
        if len(pts):
            lF = (pts - F0) @ uF
            lo, hi = max(lo, float(lF.min())), min(hi, float(lF.max()))
        spans = _tab_spans(lo, hi, sp.joint_tab_width_mm, sp.joint_tab_gap_mm)

        new = clipped
        for l0, l1 in spans:
            a0 = F0 + uF * (l0 - ext)
            a1 = F0 + uF * (l1 + ext)
            x0, x1 = xa + shift - clr / 2.0, xb + shift + clr / 2.0
            slot = np.array([a0 + nF2 * x0, a1 + nF2 * x0,
                             a1 + nF2 * x1, a0 + nF2 * x1])
            if not front.buffer(1e-6).contains(Polygon(slot)):
                warnings.append(f"{role} #{fa}: front tab at {l0 - lo:.0f} mm dropped "
                                "(its slot falls outside the front)")
                continue
            rings.append(slot)
            # (along the edge from D0, out of the wall from its front edge)
            c = [(l0, -r - 0.01), (l1, -r - 0.01),
                 (l1 + dt, -r + depth), (l0 - dt, -r + depth)]
            new = new.union(Polygon([D0 + u * a + n * o for a, o in c]))
        if new.geom_type != "Polygon":
            new = max(new.geoms, key=lambda g: g.area)
        items[k][fa] = (role, new, drings)
    return (front, rings), warnings
