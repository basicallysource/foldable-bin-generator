"use client";

/* Interactive sheet layout for separate-panels mode: drag a panel to move it,
   select it to rotate it. Edits are kept as a per-panel layout
   {fid: {cx, cy, rot}} (bounding-box centre + extra clockwise rotation in
   degrees). Between an edit and the server's recomputed geometry arriving,
   each panel is drawn with a transform that bridges the two, so it never
   jumps back. The server is the source of truth for geometry and clamping. */

import { useRef, useState } from "react";
import type { PanelExport } from "@/lib/api";

export type Layout = Record<string, { cx?: number; cy?: number; rot?: number }>;

interface Props {
  panels: PanelExport[];
  width: number;
  height: number;
  layout: Layout;
  onChange: (next: Layout) => void;
}

const FILL: Record<string, string> = { floor: "#1f3a5f", wall: "#3a2f1f", divider: "#2f3a1f", front: "#3a1f2f" };
const norm = (deg: number) => ((((deg + 180) % 360) + 360) % 360) - 180;

const ring = (pts: number[][]) =>
  "M " + pts.map(([x, y]) => `${x},${y}`).join(" L ") + " Z";

export default function LayoutEditor({ panels, width, height, layout, onChange }: Props) {
  const svgRef = useRef<SVGSVGElement>(null);
  const [selected, setSelected] = useState<number | null>(null);
  const [drag, setDrag] = useState<{
    fid: number;
    sx: number;
    sy: number;
    dx: number;
    dy: number;
  } | null>(null);

  // where each panel should be drawn right now (pending edits win over the
  // last server result)
  const current = (p: PanelExport) => {
    const l = layout[String(p.fid)] ?? {};
    return { cx: l.cx ?? p.cx, cy: l.cy ?? p.cy, rot: l.rot ?? p.rot };
  };

  /** Pin every panel where it is now (so nothing reflows), then apply `patch`. */
  const commit = (fid: number, patch: { cx?: number; cy?: number; rot?: number }) => {
    const next: Layout = {};
    for (const p of panels) next[String(p.fid)] = current(p);
    next[String(fid)] = { ...next[String(fid)], ...patch };
    onChange(next);
  };

  const toSvg = (e: React.PointerEvent) => {
    const svg = svgRef.current!;
    const pt = svg.createSVGPoint();
    pt.x = e.clientX;
    pt.y = e.clientY;
    const m = svg.getScreenCTM();
    return m ? pt.matrixTransform(m.inverse()) : pt;
  };

  const down = (e: React.PointerEvent, fid: number) => {
    (e.currentTarget as Element).setPointerCapture(e.pointerId);
    const q = toSvg(e);
    setSelected(fid);
    setDrag({ fid, sx: q.x, sy: q.y, dx: 0, dy: 0 });
  };
  const move = (e: React.PointerEvent) => {
    if (!drag) return;
    const q = toSvg(e);
    setDrag({ ...drag, dx: q.x - drag.sx, dy: q.y - drag.sy });
  };
  const up = () => {
    if (!drag) return;
    const p = panels.find((x) => x.fid === drag.fid);
    setDrag(null);
    if (!p || (Math.abs(drag.dx) < 0.05 && Math.abs(drag.dy) < 0.05)) return;
    const c = current(p);
    commit(p.fid, {
      cx: Math.round((c.cx + drag.dx) * 100) / 100,
      cy: Math.round((c.cy + drag.dy) * 100) / 100,
    });
  };

  const sel = panels.find((p) => p.fid === selected) ?? null;
  const rotate = (deg: number) => {
    if (!sel) return;
    const c = current(sel);
    commit(sel.fid, { cx: c.cx, cy: c.cy, rot: norm(c.rot + deg) });
  };
  const setRot = (deg: number) => {
    if (!sel || Number.isNaN(deg)) return;
    const c = current(sel);
    commit(sel.fid, { cx: c.cx, cy: c.cy, rot: norm(deg) });
  };

  const pad = 12;
  return (
    <div className="layout-editor">
      <div className="layout-toolbar">
        <span className="layout-hint">
          {sel
            ? `${sel.role} #${sel.fid}`
            : "drag a panel to move it · click one to rotate it"}
        </span>
        <button type="button" className="ghost" disabled={!sel} onClick={() => rotate(-90)}>
          ⟲ 90°
        </button>
        <button type="button" className="ghost" disabled={!sel} onClick={() => rotate(-15)}>
          ⟲ 15°
        </button>
        <button type="button" className="ghost" disabled={!sel} onClick={() => rotate(15)}>
          ⟳ 15°
        </button>
        <button type="button" className="ghost" disabled={!sel} onClick={() => rotate(90)}>
          ⟳ 90°
        </button>
        <label className="layout-angle">
          extra angle
          <input
            type="number"
            step="1"
            disabled={!sel}
            value={sel ? Math.round(current(sel).rot * 100) / 100 : ""}
            onChange={(e) => setRot(parseFloat(e.target.value))}
          />
          °
        </label>
        <button
          type="button"
          className="ghost"
          disabled={Object.keys(layout).length === 0}
          onClick={() => {
            setSelected(null);
            onChange({});
          }}
        >
          reset layout
        </button>
      </div>
      <svg
        ref={svgRef}
        className="layout-svg"
        viewBox={`${-pad} ${-pad} ${width + 2 * pad} ${height + 2 * pad}`}
        preserveAspectRatio="xMidYMid meet"
        onPointerMove={move}
        onPointerUp={up}
        onPointerCancel={up}
        onPointerDown={(e) => {
          if (e.target === e.currentTarget) setSelected(null);
        }}
      >
        <rect x={0} y={0} width={width} height={height} fill="none"
          stroke="#445" strokeDasharray="4 3" vectorEffect="non-scaling-stroke" />
        {panels.map((p) => {
          const c = current(p);
          const d = drag && drag.fid === p.fid ? drag : null;
          const tf =
            `translate(${c.cx - p.cx + (d?.dx ?? 0)} ${c.cy - p.cy + (d?.dy ?? 0)}) ` +
            `rotate(${c.rot - p.rot} ${p.cx} ${p.cy})`;
          const on = p.fid === selected;
          return (
            <g
              key={p.fid}
              transform={tf}
              style={{ cursor: d ? "grabbing" : "grab", touchAction: "none" }}
              onPointerDown={(e) => down(e, p.fid)}
            >
              <path
                d={[p.outer, ...p.holes].map(ring).join(" ")}
                fillRule="evenodd"
                fill={FILL[p.role] ?? "#333"}
                fillOpacity={0.55}
                stroke={on ? "#ffb020" : "#ff3b30"}
                strokeWidth={on ? 2 : 1.2}
                vectorEffect="non-scaling-stroke"
              />
              <text x={p.cx} y={p.cy} fill="#cdd" fontSize={7} textAnchor="middle"
                pointerEvents="none">
                {p.role} #{p.fid}
              </text>
            </g>
          );
        })}
      </svg>
    </div>
  );
}
