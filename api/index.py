# STEP core stays frozen; the STL adapter reuses its compensation and exports.
from __future__ import annotations

import os
import sys
import tempfile

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "_lib"))

from flask import Flask, request, jsonify  # noqa: E402

from binflatten.params import FlattenParams, TesterParams  # noqa: E402
from binflatten.pipeline import process as processStep, load_model as loadStep  # noqa: E402
from binflatten.unfold import unfold as unfoldStep  # noqa: E402
from simple_stl import processSimple, readSimpleStl, unfoldSimple
from binflatten.refold import verify_refold  # noqa: E402
from binflatten.export import to_svg as stepSvg, to_dxf as stepDxf, to_preview_svg as stepPreview  # noqa: E402
from binflatten.tester import tester_svg, tester_dxf, tester_preview_svg  # noqa: E402

from separate_panels import SeparateParams, build_separate_pattern, build_multi_pattern, unfold_with_seams  # noqa: E402
from binflatten.export import build_geometry  # noqa: E402
from binflatten.unfold import FlatPattern, Panel2D  # noqa: E402
import numpy as np  # noqa: E402
from simple_export import toSimpleSvg, toSimpleDxf, toSimplePreview


def to_svg(geometry, params):
    return toSimpleSvg(geometry, params) if hasattr(geometry, "cut_segments") else stepSvg(geometry, params)


def to_dxf(geometry, params):
    return toSimpleDxf(geometry, params) if hasattr(geometry, "cut_segments") else stepDxf(geometry, params)


def to_preview_svg(pattern, geometry, params):
    return toSimplePreview(pattern, geometry, params) if hasattr(geometry, "cut_segments") else stepPreview(pattern, geometry, params)


app = Flask(__name__)
# Vercel caps request bodies at 4.5 MB anyway; bin STEP exports are ~50 KB.
app.config["MAX_CONTENT_LENGTH"] = 4 * 1024 * 1024


def load_model(path):
    return readSimpleStl(path) if path.lower().endswith('.stl') else loadStep(path)


def unfold(model, params):
    return unfoldSimple(model, params) if hasattr(model, 'simple_links') else unfoldStep(model, params)


def process(path, params):
    if path.lower().endswith('.stl'):
        _, pattern, geometry = processSimple(path, params)
        return pattern, geometry
    return processStep(path, params)


def process_separate(path, params, sep):
    """Unfold with no fold compensation (nothing folds), then cut each panel
    on its own with tab/slot joints at the former folds."""
    import dataclasses
    if not params.part_name:
        params.part_name = os.path.splitext(os.path.basename(path))[0]
    p = dataclasses.replace(params, fold_comp_factor=0.0)
    model = load_model(path)
    if path.lower().endswith((".step", ".stp")):
        # same construction as combined bins: the front takes only slots, the
        # side walls tab into it (corner cross-section joints)
        sfp, warns = build_multi_pattern([model], [params.part_name], p, sep)
    else:
        fp = unfold_with_seams(model, p, sep)
        sfp, warns = build_separate_pattern(fp, p.material_thickness_mm, sep)
    geom = build_geometry(sfp, p)
    # panels may be placed by hand, so the sheet is measured from the origin
    # (not from the panels' own minimum) to keep editor coordinates stable
    _, mx = sfp.bounds()
    geom.width, geom.height = float(mx[0]), float(mx[1])
    geom.warnings = [w for w in geom.warnings if 'disconnected pieces' not in w] + warns
    return sfp, geom


def process_multi(paths, stems, params, sep):
    """Several bins (STEP, machine coordinates) -> one shared floor + every
    wall as its own piece, back-to-back walls merged into dividers."""
    import dataclasses
    if any(not p.lower().endswith((".step", ".stp")) for p in paths):
        raise ValueError("combined bins need STEP files (STL is single-bin only)")
    if not params.part_name:
        params.part_name = "+".join(stems)
    p = dataclasses.replace(params, fold_comp_factor=0.0)
    sfp, warns = build_multi_pattern([load_model(x) for x in paths], stems, p, sep)
    geom = build_geometry(sfp, p)
    _, mx = sfp.bounds()
    geom.width, geom.height = float(mx[0]), float(mx[1])
    geom.warnings = [w for w in geom.warnings if "disconnected pieces" not in w] + warns
    return sfp, geom


def export_each_panel(sfp, params, stem):
    """One SVG/DXF per panel of a separate-panels pattern, each moved to the
    origin, through the same kerf/export path as the combined sheet."""
    out = []
    for orig in sfp.panels:
        pan = orig
        shift = -np.asarray(pan.poly).min(0)
        one = FlatPattern(warnings=[], shell_face_ids=sfp.shell_face_ids,
                          root_fid=sfp.root_fid, frame=sfp.frame)
        one.panels.append(Panel2D(pan.fid, pan.role, pan.poly + shift,
                                  pan.centroid + shift,
                                  [h + shift for h in pan.holes]))
        g = build_geometry(one, params)
        name = f"{stem}_{pan.role}_{pan.fid}"
        lo, hi = np.asarray(orig.poly).min(0), np.asarray(orig.poly).max(0)
        out.append(dict(name=name, role=pan.role, fid=pan.fid,
                        # for the layout editor: outline + holes in sheet
                        # coordinates, bounding-box centre, applied rotation
                        outer=np.round(orig.poly, 2).tolist(),
                        holes=[np.round(h, 2).tolist() for h in orig.holes],
                        cx=round(float((lo[0] + hi[0]) / 2), 2),
                        cy=round(float((lo[1] + hi[1]) / 2), 2),
                        rot=float(getattr(orig, "user_rot", 0.0)),
                        width=round(g.width, 2), height=round(g.height, 2),
                        svg=stepSvg(g, params), dxf=stepDxf(g, params)))
    return out


def _params_from_form(form) -> FlattenParams:
    # same filtering rev01's app.py used
    return FlattenParams.from_dict({k: form.get(k) for k in form
                                    if k in FlattenParams.__dataclass_fields__})


def _save_step_upload():
    """Validate the uploaded STEP and park it in a temp file (read_step wants a
    path). Returns (path, original_stem, error_response)."""
    f = request.files.get("file")
    if not f or not f.filename:
        return None, None, (jsonify(error="no file"), 400)
    ext = os.path.splitext(f.filename)[1].lower()
    if ext not in (".step", ".stp", ".stl"):
        return None, None, (jsonify(error=f"unsupported '{ext}'; upload STEP or a floor-down faceted open-bin STL"), 400)
    fd, path = tempfile.mkstemp(suffix=ext)
    with os.fdopen(fd, "wb") as out:
        out.write(f.read())
    return path, os.path.splitext(os.path.basename(f.filename))[0], None


def _save_uploads():
    """All uploaded files (one bin, or several for a combined bin). Returns
    ([path], [stem], error_response)."""
    files = [f for f in request.files.getlist("file") if f and f.filename]
    if not files:
        return [], [], (jsonify(error="no file"), 400)
    paths, stems = [], []
    for f in files:
        ext = os.path.splitext(f.filename)[1].lower()
        if ext not in (".step", ".stp", ".stl"):
            for x in paths:
                os.unlink(x)
            return [], [], (jsonify(error=f"unsupported '{ext}'; upload STEP or a floor-down faceted open-bin STL"), 400)
        fd, path = tempfile.mkstemp(suffix=ext)
        with os.fdopen(fd, "wb") as out:
            out.write(f.read())
        paths.append(path)
        stems.append(os.path.splitext(os.path.basename(f.filename))[0])
    return paths, stems, None


@app.route("/api/defaults")
def defaults_route():
    """Parameter defaults straight from the dataclasses — the UI builds its
    form from these so Python stays the single source of truth."""
    tdef = TesterParams().to_dict()
    tdef["dash_values_mm"] = ", ".join(f"{x:g}" for x in tdef["dash_values_mm"])
    tdef["gap_values_mm"] = ", ".join(f"{x:g}" for x in tdef["gap_values_mm"])
    return jsonify(flatten={**FlattenParams().to_dict(), **SeparateParams().to_dict()}, tester=tdef)


@app.route("/api/process", methods=["POST"])
def process_route():
    paths, stems, err = _save_uploads()
    if err:
        return err
    try:
        params = _params_from_form(request.form)
        sep = SeparateParams.from_dict({k: request.form.get(k) for k in request.form})
        panels = None
        if len(paths) > 1:
            # combined bin: shared floor, so the panels are always separate
            fp, geom = process_multi(paths, stems, params, sep)
            panels = export_each_panel(fp, params, params.part_name)
        else:
            path, stem = paths[0], stems[0]
            if not params.part_name:
                params.part_name = stem
            if sep.separate_panels:
                fp, geom = process_separate(path, params, sep)
                panels = export_each_panel(fp, params, params.part_name)
            else:
                fp, geom = process(path, params)
        preview = to_preview_svg(fp, geom, params)
        svg = to_svg(geom, params)
        dxf = to_dxf(geom, params)
    except Exception as e:  # surface geometry errors to the UI
        return jsonify(error=f"{type(e).__name__}: {e}"), 500
    finally:
        for x in paths:
            os.unlink(x)

    return jsonify(
        preview=preview,
        warnings=geom.warnings,
        width=round(geom.width, 2),
        height=round(geom.height, 2),
        n_panels=len(fp.panels),
        n_folds=len(fp.folds),
        root=fp.root_fid,
        shell_face_ids=fp.shell_face_ids,
        svg=svg,
        dxf=dxf,
        **({"panels": panels} if panels else {}),
        **({"cut_segments": [{"panels": cut["panels"], "points": cut["points"].tolist()} for cut in geom.cut_segments]} if hasattr(geom, "cut_segments") else {}),
    )


@app.route("/api/refold", methods=["POST"])
def refold_route():
    """Fold the generated pattern back up in 3D and compare it to the CAD:
    silhouette overlays, outermost dimensions and a three.js scene."""
    path, _stem, err = _save_step_upload()
    if err:
        return err
    try:
        params = _params_from_form(request.form)
        model = load_model(path)
        fp = unfold(model, params)
        rep = verify_refold(model, fp, params)
        rep["warnings"] = (rep.get("warnings") or []) + (fp.warnings or [])
        if hasattr(fp, 'cut_segments'):
            rep['cut_segments'] = [{'panels': cut['panels'], 'points': cut['points'].tolist()} for cut in fp.cut_segments]
    except Exception as e:
        return jsonify(error=f"{type(e).__name__}: {e}"), 500
    finally:
        os.unlink(path)
    return jsonify(rep)


@app.route("/api/model3d", methods=["POST"])
def model3d_route():
    """Planar CAD faces of the uploaded STEP as three.js shapes — for the
    model-preview modal. Same face→(poly, matrix) mapping the refold scene
    uses for its CAD reference layer, minus the (expensive) unfold/refold."""
    import numpy as np
    from binflatten.unfold import _plane_basis

    path, _stem, err = _save_step_upload()
    if err:
        return err
    try:
        model = load_model(path)
        s = model.unit_scale_to_mm
        cad = []
        for f in model.faces:
            if not (f.is_planar and f.outer is not None and len(f.outer) >= 3):
                continue
            ring = f.outer * s
            u, v = _plane_basis(f.normal, ring[0], ring[1])
            nrm = np.cross(u, v)
            d = ring - ring[0]
            poly = np.column_stack([d @ u, d @ v])
            M = np.eye(4)
            M[:3, :3] = np.column_stack([u, v, nrm])
            M[:3, 3] = ring[0]
            cad.append(dict(poly=np.round(poly, 3).tolist(),
                            matrix=M.flatten(order="F").tolist()))
        allp = np.vstack([f.outer * s for f in model.faces
                          if f.outer is not None and len(f.outer)])
        center = allp.mean(0)
        size = float(np.linalg.norm(allp.max(0) - allp.min(0)))
    except Exception as e:
        return jsonify(error=f"{type(e).__name__}: {e}"), 500
    finally:
        os.unlink(path)
    return jsonify(cad=cad, center=np.round(center, 2).tolist(),
                   size=round(size, 1))


@app.route("/api/tester", methods=["POST"])
def tester_route():
    try:
        tp = TesterParams.from_dict(request.form.to_dict())
        preview = tester_preview_svg(tp)
        svg = tester_svg(tp)
        dxf = tester_dxf(tp)
    except Exception as e:
        return jsonify(error=f"{type(e).__name__}: {e}"), 500
    n_cells = len(tp.dash_values_mm) * (len(tp.gap_values_mm) + (1 if tp.include_continuous else 0))
    return jsonify(preview=preview, n_cells=n_cells, svg=svg, dxf=dxf)


if __name__ == "__main__":
    app.run(debug=True, port=int(os.environ.get("PORT", "5328")))
