// A text view of the workflow canvas: run `node tools/render_ascii.js` to see
// what the browser draws (node boxes, arrows, labels) without a browser.
//
// It evaluates the canvas section of ui.html in a fake DOM — the same trick
// tests/workflow_canvas_test.js plays — so it needs the section that defines the layout and
// `workflowPanel`, and nothing else. Two comments mark where it starts and ends, and both
// files assert they are there: this tool slices between them, and the canvas test refuses a
// ui.html whose marks have moved. Renaming either mark without updating both would leave this
// tool evaluating whatever arithmetic fell out of the slice and printing a picture of it.
const fs = require('node:fs');
const vm = require('node:vm');
const html = fs.readFileSync('slop_churner/ui.html', 'utf8');

const START_MARK = '// ---- workflow canvas';
const END_MARK = '// ---- live streaming inside a task row';
const from = html.indexOf(START_MARK);
const to = html.indexOf(END_MARK);
if (from < 0 || to < 0 || to <= from) {
  console.error(`tools/render_ascii.js: no canvas section in slop_churner/ui.html — `
    + `looked for ${JSON.stringify(START_MARK)} (found at ${from}) through `
    + `${JSON.stringify(END_MARK)} (found at ${to}). If the section was renamed, this tool `
    + `and tests/workflow_canvas_test.js both need the new marks.`);
  process.exit(1);
}
const source = html.slice(from, to);
if (!/function workflowPanel/.test(source) || !/function wfLayout/.test(source)) {
  console.error('tools/render_ascii.js: the slice between the two marks is not the canvas '
    + 'section (no `workflowPanel` / `wfLayout` in it) — the marks bracket something else.');
  process.exit(1);
}

function element(name, ns) {
  const el = {
    name: name || 'div', ns: ns || null, id: '', className: '',
    dataset: {}, attrs: {}, style: {}, children: [], parent: null,
    textContent: '', value: '', disabled: false, readOnly: false, checked: false,
    append(...kids) { for (const kid of kids) { kid.parent = el; el.children.push(kid); } },
    appendChild(kid) { kid.parent = el; el.children.push(kid); return kid; },
    setAttribute(k, v) { el.attrs[k] = String(v); if (k === 'class') el.className = String(v); },
    addEventListener() {},
    querySelectorAll() { return []; }, querySelector() { return null; },
    insertBefore(kid, ref) { const at = el.children.indexOf(ref); kid.parent = el;
      el.children.splice(at < 0 ? el.children.length : at, 0, kid); return kid; },
    replaceWith() {}, remove() {},
  };
  return el;
}
function walk(node, visit) { visit(node); for (const kid of node.children || []) walk(kid, visit); }

const wf = JSON.parse(process.argv[2] || 'null') || {
  entry: 'implement', terminal: 'done',
  stages: [
    { stage_key: 'implement', label: 'Implement', optional: false, is_default: true, enabled: true, position: 0, prompt: 'p' },
    { stage_key: 'test', label: 'Tests', optional: false, is_default: true, enabled: true, position: 1, prompt: '' },
    { stage_key: 'review', label: 'Self-review', optional: true, is_default: true, enabled: true, position: 2, prompt: 'p' },
    { stage_key: 'fix', label: 'Fix', optional: false, is_default: true, enabled: true, position: 3, prompt: 'p' },
    { stage_key: 'pr', label: 'PR merge', optional: false, is_default: true, enabled: true, position: 4, prompt: '' },
    { stage_key: 'done', label: 'Done', optional: false, is_default: true, enabled: true, position: 5, prompt: null },
  ],
  edges: [
    { source: 'implement', outcome: 'pass', target: 'test' },
    { source: 'test', outcome: 'pass', target: 'review' },
    { source: 'test', outcome: 'fail', target: 'fix' },
    { source: 'review', outcome: 'pass', target: 'pr' },
    { source: 'review', outcome: 'fail', target: 'fix' },
    { source: 'pr', outcome: 'fail', target: 'fix' },
    { source: 'pr', outcome: 'pass', target: 'done' },
    { source: 'fix', outcome: 'pass', target: 'test' },
  ],
};

const context = vm.createContext({
  document: { createElement: (n) => element(n), createElementNS: (ns, n) => element(n, ns),
             querySelector: () => null, querySelectorAll: () => [] },
  $: () => null, esc: (el, t) => { el.textContent = t ?? ''; },
  selectedRun: 7, selectedStatus: 'awaiting_approval', selectedWorkflow: null,
  calls: [], api: async () => null,
  __wf: wf, __task: { task_id: 1, status: 'pending' },
});
vm.runInContext(source, context);
vm.runInContext(`wfMode = ${JSON.stringify(process.env.WF_MODE || 'flow')}`, context);
const panel = vm.runInContext('workflowPanel(__wf, __task)', context);

let canvas = null, svg = null;
walk(panel, (el) => { if (el.className.split(/\s+/).includes('wfcanvas')) canvas = canvas || el; });
walk(panel, (el) => { if (el.name === 'svg') svg = svg || el; });
const W = parseFloat(canvas.style.width), H = parseFloat(canvas.style.height);
const nodes = [], arcs = [];
walk(panel, (el) => {
  const cls = el.className.split(/\s+/);
  if (cls.includes('wfnode')) nodes.push({ key: el.dataset.stage, x: parseFloat(el.style.left), y: parseFloat(el.style.top),
    w: parseFloat(el.style.width), h: parseFloat(el.style.height) });
  if (cls.includes('wfarc')) {
    const path = el.children.find((c) => c.name === 'path');
    const text = el.children.find((c) => c.name === 'text');
    arcs.push({ cls: cls[1], src: el.attrs['data-source'], tgt: el.attrs['data-target'],
      d: path.attrs.d, label: text ? text.textContent : '', lx: text ? +text.attrs.x : 0, ly: text ? +text.attrs.y : 0 });
  }
});

const COLS = 100, ROWS = Math.max(24, Math.round(H / (H / 26)));
const grid = Array.from({ length: ROWS }, () => Array(COLS).fill(' '));
const sx = (COLS - 1) / W, sy = (ROWS - 1) / H;
const put = (x, y, ch) => {
  const c = Math.round(x * sx), r = Math.round(y * sy);
  if (r < 0 || c < 0 || r >= ROWS || c >= COLS) return;
  if (grid[r][c] === ' ') grid[r][c] = ch;
};
for (const n of nodes) {
  const x0 = Math.round(n.x * sx), x1 = Math.round((n.x + n.w) * sx);
  const y0 = Math.round(n.y * sy), y1 = Math.round((n.y + n.h) * sy);
  for (let r = y0; r <= y1; r++) for (let c = x0; c <= x1; c++) {
    const edge = r === y0 || r === y1 || c === x0 || c === x1;
    if (edge) grid[r][c] = (r === y0 && c === x0) ? '+' : (r === y1 && c === x1) ? '+' : (r === y0 && c === x1) ? '+' : (r === y1 && c === x0) ? '+' : (r === y0 || r === y1) ? '-' : '|';
  }
  const name = n.key.slice(0, x1 - x0 - 2);
  for (let i = 0; i < name.length; i++) grid[y0 + 1][x0 + 1 + i] = name[i];
}
// Flatten path "M x y C ..." into sampled points.
const nums = (d) => (d.match(/-?\d+(\.\d+)?/g) || []).map(Number);
for (const a of arcs) {
  const n = nums(a.d);
  const pts = [];
  if (a.d.includes('C')) {
    for (let u = 0; u <= 1.001; u += 0.02) {
      const m = 1 - u;
      pts.push([m**3*n[0] + 3*m*m*u*n[2] + 3*m*u*u*n[4] + u**3*n[6],
                m**3*n[1] + 3*m*m*u*n[3] + 3*m*u*u*n[5] + u**3*n[7]]);
    }
  } else { for (let i = 0; i + 1 < n.length; i += 2) pts.push([n[i], n[i + 1]]); }
  for (const [x, y] of pts) put(x, y, a.cls === 'fail' ? ':' : '.');
  put(a.lx, a.ly, a.cls === 'fail' ? 'F' : 'P');
  const c = Math.round(a.lx * sx), r = Math.round(a.ly * sy);
  if (grid[r] && grid[r][c]) { const word = a.label; for (let i = 0; i < word.length; i++) if (grid[r][c + i] && grid[r][c+i] !== '-' && grid[r][c+i] !== '|') grid[r][c + i] = word[i]; }
}
console.log(`canvas ${W} x ${H}px  nodes=${nodes.length} edges=${arcs.length}`);
console.log(grid.map((r) => r.join('')).join('\n'));
for (const n of nodes) console.log(`  ${n.key}: x=${n.x} y=${n.y}`);
// Where the outcome words are written, and whether any two plates overlap.
const plates = arcs.map((a) => ({ what: `${a.src}-${a.tgt}-${a.cls}`, x: a.lx, y: a.ly, w: a.label.length * 6.2 + 12 }));
for (const p of plates) console.log(`  label ${p.what} at ${p.x.toFixed(0)},${p.y.toFixed(0)}`);
let clashes = 0;
for (let i = 0; i < plates.length; i++) for (let j = i + 1; j < plates.length; j++) {
  const a = plates[i], b = plates[j];
  if (Math.abs(a.y - b.y) < 17 && Math.abs(a.x - b.x) < (a.w + b.w) / 2) {
    clashes++;
    console.log(`  CLASH ${a.what} / ${b.what}`);
  }
}
console.log(`label plates: ${plates.length}, overlapping: ${clashes}`);
