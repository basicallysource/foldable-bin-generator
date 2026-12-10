/* Typed client for the stateless Python API (api/index.py).
   The browser keeps the uploaded STEP File and posts it with every request;
   SVG/DXF come back inline and are saved client-side as Blobs. */

export type FormValues = Record<string, string>;

export interface ProcessResult {
  error?: string;
  preview: string;
  svg: string;
  dxf: string;
  warnings: string[];
  width: number;
  height: number;
  n_panels: number;
  n_folds: number;
  root: number;
  shell_face_ids: number[];
  panels?: PanelExport[]; // only in separate-panels mode
}

export interface PanelExport {
  name: string;
  role: string;
  fid: number;
  width: number;
  height: number;
  svg: string;
  dxf: string;
  // layout editor (separate-panels mode): outline + holes in sheet coordinates,
  // bounding-box centre, and the extra user rotation the server applied
  outer: number[][];
  holes: number[][][];
  cx: number;
  cy: number;
  rot: number;
}

export interface RefoldView {
  name: string;
  iou: number;
  svg: string;
  cad_size: number[];
  refold_size: number[];
  size_diff: number[];
}

export interface RefoldReport {
  error?: string;
  views: RefoldView[];
  extents: Record<string, { cad: number; refold: number; diff: number }>;
  warnings: string[];
  scene: RefoldScene;
}

export interface ScenePanel {
  poly: number[][];
  holes?: number[][][];
  matrix: number[];
  thickness: number;
}

export interface RefoldScene {
  panels: ScenePanel[];
  cad: { poly: number[][]; matrix: number[] }[];
  center: number[];
  size: number;
}

export interface CadScene {
  error?: string;
  cad: { poly: number[][]; matrix: number[] }[];
  center: number[];
  size: number;
}

export interface TesterResult {
  error?: string;
  preview: string;
  svg: string;
  dxf: string;
  n_cells: number;
}

export interface Defaults {
  flatten: Record<string, string | number | boolean>;
  tester: Record<string, string | number | boolean>;
}

async function postForm<T>(
  url: string,
  values: FormValues,
  file?: File,
  extra: File[] = []
): Promise<T> {
  const fd = new FormData();
  for (const [k, v] of Object.entries(values)) fd.append(k, v);
  for (const f of file ? [file, ...extra] : []) fd.append("file", f, f.name);
  let r: Response;
  try {
    r = await fetch(url, { method: "POST", body: fd });
  } catch {
    throw new Error("network error — is the API running?");
  }
  const j = await r.json().catch(() => ({ error: `HTTP ${r.status}` }));
  if (j.error) throw new Error(j.error);
  return j as T;
}

export const getDefaults = async (): Promise<Defaults> => {
  const r = await fetch("/api/defaults");
  if (!r.ok) throw new Error(`defaults: HTTP ${r.status}`);
  return r.json();
};

/** `extra` files make a combined bin: one shared floor, dividers between. */
export const processStep = (file: File, v: FormValues, extra: File[] = []) =>
  postForm<ProcessResult>("/api/process", v, file, extra);

export const refoldStep = (file: File, v: FormValues) =>
  postForm<RefoldReport>("/api/refold", v, file);

export const testerCard = (v: FormValues) =>
  postForm<TesterResult>("/api/tester", v);

export const model3d = (file: File) =>
  postForm<CadScene>("/api/model3d", {}, file);

/** Built-in bins shipped with the app (public/bins/). */
export const BUILTIN_BINS = [
  "bin_half_left.step",
  "bin_half_right.step",
  "bin_third_left.step",
  "bin_third_center.step",
  "bin_third_right.step",
];

/** Built-in combined bins: neighbouring bins on one shared floor, with a
    single divider wherever two bins' side walls meet (separate panels). */
export const BUILTIN_COMBOS: { label: string; files: string[] }[] = [
  { label: "halves: left + right", files: ["bin_half_left.step", "bin_half_right.step"] },
  {
    label: "thirds: left + center + right",
    files: ["bin_third_left.step", "bin_third_center.step", "bin_third_right.step"],
  },
];

/** Per-file default parameter overrides. When a model with one of these file
    names is picked (built-in or user upload), the listed values replace the
    global defaults for that file; every other field keeps its current value.
    Switching to a file without an override reverts the field to the global
    default. Keys are lower-case file names. */
export const FILE_DEFAULT_OVERRIDES: Record<string, FormValues> = {
  // half bins: 3 corner tabs instead of the global default
  "bin_half_left.step": { seam_tab_count: "3" },
  "bin_half_right.step": { seam_tab_count: "3" },
};

export const defaultOverridesFor = (name: string): FormValues =>
  FILE_DEFAULT_OVERRIDES[name.toLowerCase()] ?? {};

export async function loadBuiltinBin(name: string): Promise<File> {
  const r = await fetch(`/bins/${name}`);
  if (!r.ok) throw new Error(`could not load built-in ${name}`);
  return new File([await r.blob()], name, { type: "application/octet-stream" });
}

export function downloadText(text: string, filename: string) {
  const mime = filename.endsWith(".svg") ? "image/svg+xml" : "application/dxf";
  const url = URL.createObjectURL(new Blob([text], { type: mime }));
  const a = document.createElement("a");
  a.href = url;
  a.download = filename;
  a.click();
  setTimeout(() => URL.revokeObjectURL(url), 5000);
}

/* dataclass defaults (numbers/bools) -> form-value strings, matching how the
   rev01 Jinja template rendered them into inputs */
export function toFormValues(d: Record<string, string | number | boolean>): FormValues {
  const out: FormValues = {};
  for (const [k, v] of Object.entries(d)) {
    if (typeof v === "boolean") out[k] = v ? "true" : "false";
    else out[k] = String(v);
  }
  return out;
}
