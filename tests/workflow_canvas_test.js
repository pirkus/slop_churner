// The run's workflow as a canvas: a node per stage, a labelled arrow per edge,
// each stage's instructions editable on the node they belong to, and an 'enabled'
// checkbox on the stage the graph marks optional — editable while the run awaits
// approval, read-only once it is past plan review.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const html = fs.readFileSync('slop_churner/ui.html', 'utf8');

// -- the canvas renderer itself (layout + workflowPanel + stage editors) -----
const from = html.indexOf('// ---- workflow canvas');
const to = html.indexOf('// ---- live streaming inside a task row');
assert.ok(from > 0 && to > from, 'ui.html must have a workflow canvas section');
const source = html.slice(from, to);

assert.ok(/function workflowPanel\(workflow, task\)/.test(source),
  'ui.html must render the run detail through workflowPanel(workflow, task)');
assert.ok(source.includes('WF_SVG_NS') && source.includes('document.createElementNS'),
  'the edge overlay must be real SVG (createElementNS), not <div>s styled as arrows');
assert.ok(/api\(`\/api\/runs\/\$\{selectedRun\}\/workflow`/.test(source)
  && /api\(`\/api\/runs\/\$\{selectedRun\}\/workflow\/reset`/.test(source),
  'a stage editor must save through PUT /workflow and reset through POST /workflow/reset');
// Turning an optional stage on or off is the same endpoint with `enabled` on the
// stage entry (see Store.set_stage_enabled), so the switch shares the PUT.
assert.ok(/function wfToggleRow\(stage, editable, errEl, runId\)/.test(source)
  && /JSON\.stringify\(\{ stages: \[\{ stage_key: stage\.stage_key, enabled: wanted \}\] \}\)/.test(source),
  'an optional stage must carry an enabled switch PUTing {stage_key, enabled}');
// How hard a stage thinks is the other half of the same PUT: `thinking` on the
// stage entry (web._update_workflow -> Store.set_stage_thinking), offered as the
// levels the payload names in `thinking_levels`.
assert.ok(/function wfThinkingRow\(stage, workflow, editable\)/.test(source)
  && /sel\.className = "wfthinking"/.test(source)
  && /s\.handler === WF_AGENT_HANDLER/.test(source),
  'a run_agent stage must carry a thinking select on its node');
assert.ok(/workflow\.thinking_levels/.test(source) && /WF_THINKING_LEVELS/.test(source),
  'the level select is built from the payload thinking_levels, falling back to a fixed list');
assert.ok(/if \(editors\.hasPrompt\) edit\.prompt = editors\.ta\.value/.test(source)
  && /if \(editors\.thinking\) edit\.thinking = editors\.thinking\.value/.test(source),
  'a stage save PUTs {stage_key, prompt, thinking}, or just {stage_key, thinking} for an agent stage with no prompt');

// -- the styling the panel's classes are the hook for ------------------------
for (const [needle, why] of [
  ['.wfnode.active {', 'a hook to flag the stage the run is on'],
  ['.wfnode.failed {', 'a hook for the stage a task failed on'],
  ['.wfnode.off {', 'a hook for a stage the graph skips'],
  ['.wfnode.terminal {', 'a distinct style for the terminal stage'],
  ['textarea.wfprompt', 'the per-stage prompt editor'],
  ['.wfnode .wfbuttons', 'the Save / Reset to default row'],
  ['.wfnode select.wfthinking {', 'the per-stage thinking level select'],
  ['.wfnode .wfthinkrow {', 'the row a level select sits on'],
  ['.wftoggle {', 'the enabled switch an optional stage carries'],
  ['.wferr {', 'the line a 400/409 is shown on'],
  ['.wfhint {', 'the "stage order and edges are fixed" hint'],
  ['.planwf {', 'the same switch, in the plan-review/approve area'],
]) {
  assert.ok(html.includes(needle), `ui.html is missing ${needle} (${why})`);
}
assert.match(html, /\.wfsvg \.wfarc\.pass \.wfpath[^}]*var\(--green\)/,
  'a pass edge must be drawn green');
assert.match(html, /\.wfsvg \.wfarc\.fail \.wfpath[^}]*var\(--red\)/,
  'a fail edge must be drawn red');
assert.match(html, /\.wfedge\.fail \.wfout[^}]*var\(--red\)/,
  'the legend must colour a fail row red');
// The panel is refreshed on the edit event (and 'planned' still re-selects).
assert.ok(html.includes('name === "workflow_updated"'),
  'the live handler must react to the workflow_updated event');
assert.ok(html.includes('name === "planned"'),
  'the live handler must still react to the planned event');
assert.ok(html.includes('api("/api/runs/" + id + "/workflow")'),
  'selectRun must fetch the workflow alongside the run');
assert.ok(/name === "workflow_updated"[\s\S]{0,300}refreshWorkflow\(\)/.test(html),
  'the workflow_updated event must rebuild the canvas from the event payload');
assert.ok(/name === "workflow_updated"[\s\S]{0,400}wfSyncPlanToggles\(data\)/.test(html)
  && /function wfSyncPlanToggles\(workflow\)/.test(source),
  'a workflow edit from anywhere re-checks the approve-area switches off the server copy');
assert.ok(/name === "planned"\) \{[\s\S]{0,260}selectRun\(id\)/.test(html),
  'a republished plan (planned) must re-select the run so the new prompts show');
assert.ok(/const wfTask = canvasTask\(data\.tasks\);[\s\S]{0,300}workflowPanel\(selectedWorkflow, wfTask\)/.test(html),
  'renderRun draws the canvas from the fetched workflow and the task the run is on');
assert.ok(/function updateTaskRow[\s\S]{0,520}wfNoteStage\(d\)/.test(html),
  'a patched task row keeps the stage a task failed on flagged');
assert.ok(/function syncTaskRows[\s\S]{0,900}wfFlagTask\(canvasTask\(tasks\)\)/.test(html),
  'the SSE-lost poll fallback re-picks (and so re-flags) the canvas task');
assert.ok(/function wfFlagTask[\s\S]{0,520}refreshWorkflow\(\)/.test(html),
  'a change of the flagged task redraws the canvas');
assert.ok(/name === "task_updated"[\s\S]{0,700}wfFollowTask\(data\)/.test(html),
  'every task_updated re-picks the flagged task, so the one that fails the task is redrawn');
assert.ok(/api\("\/api\/runs\/" \+ id \+ "\/transcript"\)/.test(html)
  && /async function selectRun[\s\S]{0,1700}wfNoteTranscript\(steps\)[\s\S]{0,400}renderRun\(data\)/.test(html),
  'a run loaded fresh seeds the stage a task ran from the persisted transcript, before the first render');
assert.ok(/async function selectRun[\s\S]{0,1700}await wfNoteFailedStage\(canvasTask\(selectedTasks\)\)[\s\S]{0,200}renderRun\(data\)/.test(html),
  'and refines the failed task it is about to flag from that task\'s step rows first');
assert.ok(/function wfNoteFailedStage[\s\S]{0,700}api\(`\/api\/runs\/\$\{selectedRun\}\/tasks\/\$\{id\}`\)/.test(html),
  'a failed task the transcript never spoke about is flagged from its saved step rows');

// -- minimal fake DOM --------------------------------------------------------
function element(name, ns) {
  const el = {
    name: name || 'div', ns: ns || null, id: '', className: '',
    dataset: {}, attrs: {}, style: {}, children: [], parent: null,
    textContent: '', value: '', disabled: false, readOnly: false, checked: false,
    append(...kids) { for (const kid of kids) { kid.parent = el; el.children.push(kid); } },
    appendChild(kid) { kid.parent = el; el.children.push(kid); return kid; },
    setAttribute(key, val) {
      el.attrs[key] = String(val);
      // class and className are the same attribute on a real element.
      if (key === 'class') el.className = String(val);
    },
    // Enough of the DOM the plan-review block touches while it builds itself:
    // it asks the task list what rows it has (renumber/approve) and registers
    // drag handlers it is not asked to run here.
    addEventListener(type, fn) { (el.listeners ||= {})[type] = fn; },
    querySelectorAll(sel) { return descendants(el).filter((n) => matches(n, sel)); },
    querySelector(sel) { return el.querySelectorAll(sel)[0] || null; },
    insertBefore(kid, ref) {
      const at = el.children.indexOf(ref);
      kid.parent = el;
      el.children.splice(at < 0 ? el.children.length : at, 0, kid);
      return kid;
    },
    replaceWith(next) {
      const p = el.parent;
      if (!p) return;
      p.children[p.children.indexOf(el)] = next;
      next.parent = p;
    },
    remove() {
      const p = el.parent;
      if (p) p.children.splice(p.children.indexOf(el), 1);
    },
  };
  return el;
}

// ".planrow .num" / ".planrow:not(.dragging)": a descendant selector matched by
// class, which is all the plan-review block asks for.
function matches(el, sel) {
  const parts = String(sel).replace(/:not\([^)]*\)/g, '').trim().split(/\s+/);
  const last = parts[parts.length - 1].split('.').filter(Boolean);
  if (!last.every((c) => String(el.className).split(/\s+/).includes(c))) return false;
  let node = el.parent;
  for (let i = parts.length - 2; i >= 0; i--) {
    const want = parts[i].split('.').filter(Boolean);
    while (node && !want.every((c) => String(node.className).split(/\s+/).includes(c))) {
      node = node.parent;
    }
    if (!node) return false;
    node = node.parent;
  }
  return true;
}

function walk(node, visit) {
  visit(node);
  for (const kid of node.children || []) walk(kid, visit);
}
function descendants(root) {
  const out = [];
  walk(root, (el) => { if (el !== root) out.push(el); });
  return out;
}
function findAll(root, cls) {
  const hits = [];
  walk(root, (el) => { if (String(el.className).split(/\s+/).includes(cls)) hits.push(el); });
  return hits;
}
function findOne(root, cls) {
  const hits = findAll(root, cls);
  assert.equal(hits.length, 1, `expected exactly one .${cls}`);
  return hits[0];
}
function findById(root, id) {
  let hit = null;
  walk(root, (el) => { if (!hit && el.id === id) hit = el; });
  return hit;
}
function classes(el) { return String(el.className).split(/\s+/).filter(Boolean); }
function hasClass(el, cls) { return classes(el).includes(cls); }
function assertClasses(el, ...extra) {
  assert.deepEqual(classes(el).slice().sort(), ['wfnode', ...extra].sort(),
    `${el.dataset.stage} node carries the wrong classes`);
}

// -- the workflow the API hands the panel (`GET /api/runs/<id>/workflow`) ----
// Every stage row carries the `thinking` level the API reports for it, and the
// payload names the levels *this run's model* supports in `thinking_levels` —
// deliberately narrower than the fallback list the page uses when no levels are
// named, so "which list is on the node" is a thing a test can tell apart.
const REVIEW_PROMPT = 'Review {title} ({task_id}) against {base}; tests:\n{test_output}';
const workflow = {
  entry: 'implement',
  terminal: 'done',
  thinking_levels: ['off', 'low', 'medium', 'high', 'xhigh'],
  stages: [
    { stage_key: 'implement', label: 'Implement', handler: 'run_agent', template_key: 'implement',
      optional: false, enabled: true, thinking: 'medium', position: 0,
      prompt: 'Build {title} ({task_id}): {description}', default_prompt: 'Build {title} ({task_id}): {description}' },
    { stage_key: 'test', label: 'Tests', handler: 'run_tests', template_key: null,
      optional: false, enabled: true, thinking: 'low', position: 1, prompt: '', default_prompt: '' },
    { stage_key: 'review', label: 'Self-review', handler: 'run_agent', template_key: 'review',
      optional: true, enabled: true, thinking: 'high', position: 2, prompt: REVIEW_PROMPT, default_prompt: REVIEW_PROMPT },
    { stage_key: 'fix', label: 'Fix', handler: 'run_agent', template_key: 'fix',
      optional: false, enabled: true, thinking: 'low', position: 3,
      prompt: 'Repair {title} at {stage} (iteration {iteration}): {error}', default_prompt: 'Repair {title} at {stage} (iteration {iteration}): {error}' },
    { stage_key: 'pr', label: 'PR merge', handler: 'open_pr', template_key: null,
      optional: false, enabled: true, thinking: 'low', position: 4, prompt: '', default_prompt: '' },
    { stage_key: 'done', label: 'Done', handler: '', template_key: null,
      optional: false, enabled: true, thinking: 'low', position: 5, prompt: null, default_prompt: null },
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

const detail = element('section');
detail.id = 'detail';
const context = vm.createContext({
  document: {
    createElement: (name) => element(name),
    createElementNS: (ns, name) => element(name, ns),
    // A canvas edit reaches outside `#workflow`: `wfSyncPlanToggles` asks the
    // document for the approve-area row, so the fake document resolves selectors
    // over the detail element it owns (the panel is refreshed into `detail`).
    querySelector: (sel) => detail.querySelector(sel),
    querySelectorAll: (sel) => detail.querySelectorAll(sel),
  },
  $: (id) => findById(detail, id),
  esc: (el, text) => { el.textContent = text ?? ''; },
  selectedRun: 7,
  selectedStatus: 'awaiting_approval',
  selectedWorkflow: null,
  workflow,
  calls: [],
  apiResult: null,
  apiError: null,
  api: async (path, opts) => {
    context.calls.push({ path, opts });
    if (context.apiError) throw context.apiError;
    return context.apiResult;
  },
});
vm.runInContext(source, context);
const px = (v) => parseFloat(v) || 0;
const build = (wf, task) => {
  context.__wf = wf;
  context.__task = task;
  return vm.runInContext('workflowPanel(__wf, __task)', context);
};

function nodeOf(panel, stage) {
  const hit = findAll(panel, 'wfnode').find((n) => n.dataset.stage === stage);
  assert.ok(hit, `the canvas has no .wfnode for stage '${stage}'`);
  return hit;
}
function editorOf(panel, stage) {
  const node = nodeOf(panel, stage);
  return { node, ta: findOne(node, 'wfprompt'), save: findOne(node, 'wfsave'),
           reset: findOne(node, 'wfreset'), err: findOne(node, 'wferr') };
}
// A node's level select, or null: only an agent stage that still runs has one.
function thinkingOf(node) {
  const hits = findAll(node, 'wfthinking');
  assert.ok(hits.length <= 1, `${node.dataset.stage} carries more than one level select`);
  return hits[0] || null;
}
function optionsOf(sel) {
  return (sel.children || []).filter((c) => c.name === 'option');
}

const awaiting = { task_id: 1, status: 'pending' };   // nothing running yet

// -- the canvas: a node per stage, in position order -------------------------
{
  const panel = build(workflow, awaiting);
  assert.equal(panel.id, 'workflow', 'the panel needs an id so an edit can refresh it in place');
  assert.deepEqual(findAll(panel, 'wfnode').map((n) => n.dataset.stage),
    ['implement', 'test', 'review', 'fix', 'pr', 'done'],
    'one .wfnode per stage, in position order');
  const implement = nodeOf(panel, 'implement');
  assert.equal(findOne(implement, 'wflabel').textContent, 'Implement');
  assert.equal(findOne(implement, 'wfkey').textContent, 'implement');
  // left→right, wrapped into rows of WF_COLS nodes
  const boxes = findAll(panel, 'wfnode');
  assert.ok(px(boxes[1].style.left) > px(boxes[0].style.left)
    && px(boxes[1].style.top) === px(boxes[0].style.top),
    'stages in a row are laid out left to right');
  assert.ok(px(boxes[3].style.top) > px(boxes[0].style.top), 'the rows wrap below the first row');
  assertClasses(nodeOf(panel, 'done'), 'terminal');
  assert.ok(findAll(panel, 'wfnode').filter((n) => hasClass(n, 'terminal')).length === 1,
    'only the terminal node is styled as the end of the run');
  for (const n of boxes) {
    assert.ok(!hasClass(n, 'active') && !hasClass(n, 'failed') && !hasClass(n, 'off'),
      `the '${n.dataset.stage}' node flags nothing while nothing is running`);
  }
  assert.ok(findOne(panel, 'wfhint').textContent.includes('fixed'),
    'the panel says stage order/edges are fixed for now');

  // `position` decides the order, not the order the API happened to list them in.
  const shuffled = JSON.parse(JSON.stringify(workflow));
  shuffled.stages.reverse();
  assert.deepEqual(findAll(build(shuffled, awaiting), 'wfnode').map((n) => n.dataset.stage),
    ['implement', 'test', 'review', 'fix', 'pr', 'done'],
    'nodes follow the stage `position`, not the order they arrived in');
}

// -- the edges: an SVG arrow per edge, fail red and labelled 'fail' ----------
{
  const panel = build(workflow, awaiting);
  const canvas = findOne(panel, 'wfcanvas');
  const svg = canvas.children[0];
  assert.equal(svg.name, 'svg');
  assert.equal(svg.ns, 'http://www.w3.org/2000/svg', 'the overlay must be a real SVG element');

  const arcs = findAll(panel, 'wfarc');
  assert.equal(arcs.length, workflow.edges.length, 'one SVG arrow per edge of the graph');
  assert.equal(arcs.filter((a) => hasClass(a, 'pass')).length, 5);
  assert.equal(arcs.filter((a) => hasClass(a, 'fail')).length, 3);
  for (const arc of arcs) {
    const paths = (arc.children || []).filter((c) => c.name === 'path');
    assert.equal(paths.length, 2, 'an edge is drawn as a curve plus its arrowhead');
    assert.ok(paths.every((p) => p.ns === 'http://www.w3.org/2000/svg'));
    assert.ok(paths[0].attrs.d.startsWith('M ') && paths[0].attrs.d.includes('C'),
      'the curve is a real path');
    const label = (arc.children || []).find((c) => c.name === 'text');
    assert.ok(label, 'every arrow is labelled with its outcome');
    assert.equal(label.textContent, arc.attrs['data-outcome']);
    assert.ok(hasClass(arc, arc.attrs['data-outcome']),
      'the arrow carries its outcome as its style class');
  }
  const failArcs = arcs.filter((a) => hasClass(a, 'fail'));
  assert.deepEqual(failArcs.map((a) => `${a.attrs['data-source']}->${a.attrs['data-target']}`),
    ['test->fix', 'review->fix', 'pr->fix'],
    'every failing gate routes back to fix');
  assert.ok(failArcs.every((a) => a.children.some((c) => c.name === 'text' && c.textContent === 'fail')) &&
    !failArcs.some((a) => a.children.some((c) => c.textContent === 'pass')),
    'a fail arrow is labelled fail, not pass');

  // Each label sits on its own curve, so a pair joined in both directions
  // (test -> fix and fix -> test) does not write one word over the other.
  const where = (arc) => {
    const t = arc.children.find((c) => c.name === 'text');
    return [parseFloat(t.attrs.x), parseFloat(t.attrs.y)];
  };
  const toFix = arcs.find((a) => a.attrs['data-source'] === 'test' && a.attrs['data-target'] === 'fix');
  const fromFix = arcs.find((a) => a.attrs['data-source'] === 'fix' && a.attrs['data-target'] === 'test');
  const [ax, ay] = where(toFix);
  const [bx, by] = where(fromFix);
  assert.ok(Math.hypot(ax - bx, ay - by) > 30,
    'the labels of a two-way pair are drawn apart from each other');
  const w = parseFloat(canvas.style.width), h = parseFloat(canvas.style.height);
  for (const arc of arcs) {
    const [x, y] = where(arc);
    assert.ok(x >= 0 && x <= w && y >= 0 && y <= h,
      'every arrow and its label stays inside the canvas the panel sized');
  }

  // The same edges, spelled out under the canvas.
  const rows = findAll(panel, 'wfedge');
  assert.equal(rows.length, workflow.edges.length, 'one legend row per edge');
  assert.deepEqual(rows.map((r) => findOne(r, 'wfind').textContent),
    workflow.edges.map((e) => `${e.source} → ${e.target}`));
  const testToFix = rows.find((r) => findOne(r, 'wfind').textContent === 'test → fix');
  assert.ok(testToFix, 'the legend names the test → fix transition');
  assertClassesNamed(testToFix, 'wfedge', 'fail');
  assert.equal(findOne(testToFix, 'wfout').textContent, 'fail');
  const passRow = rows.find((r) => findOne(r, 'wfind').textContent === 'implement → test');
  assertClassesNamed(passRow, 'wfedge', 'pass');
}
function assertClassesNamed(el, ...expected) {
  assert.deepEqual(classes(el).slice().sort(), expected.slice().sort());
}

// -- the highlight: a task status flags the stage doing it -------------------
{
  const map = { implementing: 'implement', testing: 'test', review: 'review',
                fixing: 'fix', pr: 'pr', done: 'done' };
  for (const [status, stage] of Object.entries(map)) {
    const panel = build(workflow, { task_id: 2, status });
    const flagged = findAll(panel, 'wfnode').filter((n) => hasClass(n, 'active'));
    assert.deepEqual(flagged.map((n) => n.dataset.stage), [stage],
      `a task whose status is '${status}' must flag the '${stage}' node`);
    assertClasses(nodeOf(panel, stage),
      ...(stage === 'done' ? ['terminal', 'active'] : ['active']));
  }
  // 'pending' (a plan awaiting approval) flags nothing.
  const idle = build(workflow, { task_id: 2, status: 'pending' });
  assert.deepEqual(findAll(idle, 'wfnode').filter((n) => hasClass(n, 'active')), [],
    'nothing is running while the plan is still up for review');
  assert.equal(findOne(nodeOf(idle, 'review'), 'wfstate').textContent, '');

  // A disabled stage is drawn as off.
  const off = JSON.parse(JSON.stringify(workflow));
  off.stages[2].enabled = false;
  const panelOff = build(off, awaiting);
  const offReview = nodeOf(panelOff, 'review');
  assert.ok(hasClass(offReview, 'off'), 'the stage the run switched off is drawn .off');
  assert.equal(findOne(offReview, 'wfstate').textContent, 'off');
  assert.equal(findAll(offReview, 'wfprompt').length, 0,
    'a switched-off stage drops its prompt editor: nothing is sent there');
  assert.equal(findAll(offReview, 'wfbuttons').length, 0, '...and its Save / Reset row');
  assert.equal(findOne(offReview, 'wfcheck').checked, false,
    'the off stage still carries its switch, unchecked');
  assert.equal(findAll(offReview, 'wfthinking').length, 0,
    'a switched-off stage drops its level select too: nothing runs to ask for a level');
  assert.ok(findOne(offReview, 'wfnote').textContent.includes('switched off'),
    'the node says the stage runs nothing');
}

// -- a failed task keeps the stage it failed on flagged ----------------------
{
  vm.runInContext('wfNoteStage({ task_id: 4, status: "testing" })', context);
  const panel = build(workflow, { task_id: 4, status: 'failed' });
  const test = nodeOf(panel, 'test');
  assert.ok(hasClass(test, 'failed'), 'the stage the task failed on stays flagged');
  assert.ok(!hasClass(test, 'active'), 'a failure is not the run sitting on a stage');
  assert.equal(findOne(test, 'wfstate').textContent, 'failed here');
  assert.deepEqual(findAll(panel, 'wfnode').filter((n) => hasClass(n, 'active')), []);
}

// -- ... the same way when the run was already failed when the page loaded ---
// Nothing was watched live there: the stage comes from the run's own records,
// which is what selectRun feeds the canvas before it first renders (its step
// rows then refine the one the canvas flags, see liveFlagChecks).
{
  vm.runInContext('wfStageMemo.clear()', context);
  context.__steps = [
    { key: 'planning', text: 'planning…' },
    { key: '1:implement', text: 'did 1' },
    { key: '2:implement', text: 'did 2' },
    { key: '3:implement', text: 'tried 3' },
    { key: '3:review', text: 'REJECT: …' },
    { key: '3:fix', text: 'still broken' },
  ];
  vm.runInContext('wfNoteTranscript(__steps)', context);
  const panel = build(workflow, { task_id: 1, status: 'failed' });
  assert.ok(hasClass(nodeOf(panel, 'implement'), 'failed'),
    'task 1 is flagged on the stage its transcript ends at');
  const three = build(workflow, { task_id: 3, status: 'failed' });
  assert.ok(hasClass(nodeOf(three, 'fix'), 'failed'),
    'the transcript alone already flags a stage (refined from its step rows next)');
  assert.deepEqual(findAll(three, 'wfnode').filter((n) => hasClass(n, 'active')), [],
    'a failure is flagged as a failure, not as the run sitting on a stage');
  assert.equal(vm.runInContext('wfStageMemo.has("2")', context), true,
    'the transcript says what every task ran, not only the failed one');
}

// The half of the flagging that needs an answer from the server runs inside
// the async block under the editors.
async function liveFlagChecks() {
  // -- a failed task is flagged on the stage its own step rows end at ---------
  // The runner writes a step for every stage it starts, so its last row is the
  // stage the task was marked with when it failed — the node a live viewer saw
  // go red — where the transcript only names the last agent that streamed.
  vm.runInContext('wfStageMemo.clear()', context);
  vm.runInContext('wfNoteTranscript(__steps)', context);   // says task 3 stopped at 'fix'
  assert.equal(vm.runInContext('wfStageMemo.get("3")', context), 'fix');
  context.calls.length = 0;
  context.apiResult = { task: { task_id: 3, status: 'failed' }, running: false, steps: [
    { stage: 'implement', ok: true }, { stage: 'test', ok: false },
    { stage: 'fix', ok: true }, { stage: 'test', ok: false },
  ] };
  await vm.runInContext('wfNoteFailedStage({ task_id: 3, status: "failed" })', context);
  assert.deepEqual(context.calls.map((c) => c.path), ['/api/runs/7/tasks/3'],
    'one request, for the task the canvas is about to flag');
  assert.equal(vm.runInContext('wfStageMemo.get("3")', context), 'test',
    'the stage a failed task stopped on comes from its step rows');
  const stopped = build(workflow, { task_id: 3, status: 'failed' });
  assert.ok(hasClass(nodeOf(stopped, 'test'), 'failed'),
    'the failing stage is the one flagged');
  assert.ok(!hasClass(nodeOf(stopped, 'fix'), 'failed'),
    'not merely the last stage that streamed agent output');

  // A task whose agents streamed nothing has no transcript key at all; the same
  // rows answer for it.
  vm.runInContext('wfStageMemo.clear()', context);
  context.calls.length = 0;
  context.apiResult = { task: { task_id: 9, status: 'failed' }, running: false,
                        steps: [{ stage: 'implement', ok: true }, { stage: 'test', ok: false }] };
  await vm.runInContext('wfNoteFailedStage({ task_id: 9, status: "failed" })', context);
  assert.equal(vm.runInContext('wfStageMemo.get("9")', context), 'test');
  context.calls.length = 0;
  context.apiResult = null;
  const nine = build(workflow, { task_id: 9, status: 'failed' });
  assert.ok(hasClass(nodeOf(nine, 'test'), 'failed'));
  assert.equal(context.calls.length, 0, 'the panel itself asks for nothing new');

  // A running run asks for nothing: its task status already names the stage.
  vm.runInContext('wfStageMemo.clear()', context);
  context.calls.length = 0;
  await vm.runInContext('wfNoteFailedStage({ task_id: 5, status: "testing" })', context);
  assert.equal(context.calls.length, 0, 'no extra request while a task is running');

  // -- the flag follows a task live: the update that fails it is not missed ---
  // (the same event order the runner emits: a stage status, then 'failed')
  vm.runInContext('wfStageMemo.clear()', context);
  vm.runInContext('selectedWorkflow = workflow', context);
  vm.runInContext('selectedTasks = []; selectedWorkflowTask = null', context);
  vm.runInContext('wfFollowTask({ id: 6, status: "testing" })', context);
  const active = findById(detail, 'workflow');
  assert.ok(hasClass(nodeOf(active, 'test'), 'active'), 'a running task flags its stage');

  vm.runInContext('wfFollowTask({ id: 6, status: "failed", last_error: "tests failed" })', context);
  assert.equal(findAll(detail, 'workflow').length, 1, 'one panel, not one per event');
  const drawn = findById(detail, 'workflow');
  assert.notEqual(drawn, active, 'the event that fails a task redraws the canvas');
  assert.ok(hasClass(nodeOf(drawn, 'test'), 'failed'),
    'the redraw flags the stage the task was on, as a failure');
  assert.ok(!hasClass(nodeOf(drawn, 'test'), 'active'),
    'the node that was .active is now .failed, not left .active');
  assert.deepEqual(findAll(drawn, 'wfnode').filter((n) => hasClass(n, 'active')), [],
    'and nothing stays .active');
  assert.equal(vm.runInContext('wfStageMemo.get("6")', context), 'test',
    'the stage it was on when it failed is what the panel has to flag');
  assert.equal(vm.runInContext('selectedWorkflowTask.status', context), 'failed');

  vm.runInContext('wfFollowTask({ id: 6, status: "failed", last_error: "tests failed" })', context);
  assert.equal(findById(detail, 'workflow'), drawn,
    'a task that did not move does not redraw the panel');

  // The poll fallback re-flags the same way (it patches drift, then re-picks).
  vm.runInContext('selectedTasks = [{ task_id: 6, status: "failed" }]', context);
  vm.runInContext('wfFlagTask(canvasTask([{ task_id: 6, status: "failed", last_error: "x" }]))',
    context);
  assert.equal(findById(detail, 'workflow'), drawn,
    're-picking the same task in the same status changes nothing');
  vm.runInContext('wfFlagTask(canvasTask([{ task_id: 6, status: "fixing" }]))', context);
  const moved = findById(detail, 'workflow');
  assert.notEqual(moved, drawn,
    'a task that moved on to the next stage re-flags the canvas');
  assert.ok(hasClass(nodeOf(moved, 'fix'), 'active'),
    'and flags the stage it moved to');
}

// -- a thinking level select on every stage that runs an agent --------------
{
  const panel = build(workflow, awaiting);
  assert.deepEqual(findAll(panel, 'wfnode').filter((n) => thinkingOf(n)).map((n) => n.dataset.stage),
    ['implement', 'review', 'fix'],
    'one level select per run_agent stage, in stage order');
  for (const [stage, runs] of [['test', 'a command'], ['pr', 'a command'], ['done', 'nothing']]) {
    assert.equal(thinkingOf(nodeOf(panel, stage)), null,
      `'${stage}' runs ${runs}, so its node carries no level to pick`);
  }
  const implement = thinkingOf(nodeOf(panel, 'implement'));
  const reviewSel = thinkingOf(nodeOf(panel, 'review'));
  assert.equal(findOne(nodeOf(panel, 'implement'), 'wfthinkword').textContent, 'thinking',
    'the select says what it is picking');

  // The options are the levels *this run's model* answers in `thinking_levels` —
  // here deliberately narrower than the page's fallback list, so a node drawing
  // the payload's list instead of its own guess is something the test can see.
  assert.deepEqual(optionsOf(implement).map((o) => o.value), workflow.thinking_levels,
    'the options are the payload thinking_levels, in the order the server named them');
  assert.deepEqual(optionsOf(reviewSel).map((o) => o.value), workflow.thinking_levels,
    'every agent stage is offered the same levels');
  assert.ok(!optionsOf(implement).some((o) => o.value === 'minimal'),
    'the fallback list is not what this node offers: the payload named the levels');

  // What each select is opened on is that stage's own saved level.
  assert.equal(implement.value, 'medium', 'implement thinks at the level its stage carries');
  assert.equal(reviewSel.value, 'high', 'review at its own');
  assert.equal(thinkingOf(nodeOf(panel, 'fix')).value, 'low', 'fix at its own');

  // A level the run's model does not offer is still the level the stage has, so
  // it stays an option and stays selected rather than being redrawn as another.
  const odd = JSON.parse(JSON.stringify(workflow));
  odd.stages[0].thinking = 'max';
  const oddSel = thinkingOf(nodeOf(build(odd, awaiting), 'implement'));
  assert.deepEqual(optionsOf(oddSel).map((o) => o.value), [...workflow.thinking_levels, 'max'],
    'the offered levels keep their place and the unoffered one joins them');
  assert.equal(oddSel.value, 'max', 'the node still opens on the level the server holds');
  assert.match(optionsOf(oddSel).find((o) => o.value === 'max').textContent, /not offered/,
    'and it says this run\'s model is not the one that offers it');

  // No `thinking_levels` in the payload: the levels pi offers every model.
  const bare = JSON.parse(JSON.stringify(workflow));
  delete bare.thinking_levels;
  const bareSel = thinkingOf(nodeOf(build(bare, awaiting), 'implement'));
  assert.deepEqual(optionsOf(bareSel).map((o) => o.value),
    ['off', 'minimal', 'low', 'medium', 'high'],
    'a payload that names no levels gets the fallback list');
  assert.equal(bareSel.value, 'medium', 'and the stage is still opened on its own level');

  // A stage whose row predates the thinking column reads as workflow.DEFAULT_THINKING,
  // and keeps that level selectable even when this run's model names a narrower set.
  const legacy = JSON.parse(JSON.stringify(workflow));
  delete legacy.stages[3].thinking;
  assert.equal(thinkingOf(nodeOf(build(legacy, awaiting), 'fix')).value, 'low',
    'a stage with no level of its own opens on the one a missing level reads as');
  legacy.thinking_levels = ['off'];
  const narrowSel = thinkingOf(nodeOf(build(legacy, awaiting), 'fix'));
  assert.deepEqual(optionsOf(narrowSel).map((o) => o.value), ['off', 'low'],
    'that level is not dropped when the run\'s model does not offer it');
  assert.equal(narrowSel.value, 'low');
}

// -- per-stage editors: prefilled, and saved one stage at a time -------------
(async () => {
  await liveFlagChecks();
  const panel = build(workflow, awaiting);

  // The review node carries its own text plus Save / Reset to default.
  const review = editorOf(panel, 'review');
  const reviewThinking = thinkingOf(review.node);
  assert.equal(review.ta.value, REVIEW_PROMPT, 'the editor is prefilled with the stage prompt');
  assert.equal(review.ta.readOnly, false, 'awaiting_approval edits are writable');
  assert.equal(review.save.textContent, 'Save');
  assert.equal(review.save.disabled, false);
  assert.equal(review.reset.textContent, 'Reset to default');
  assert.equal(review.reset.disabled, false);
  assert.equal(reviewThinking.value, 'high', 'the level select is opened on the stage level');
  assert.equal(reviewThinking.disabled, false, 'and it is writable while the run awaits approval');
  // The canvas edits what a stage says *and* whether the optional one runs, but
  // only the stage the graph marks optional carries a switch.
  const toggles = findAll(panel, 'wftoggle');
  assert.deepEqual(toggles.map((r) => r.dataset.stage), ['review'],
    'only a stage the store marks optional gets an enable/disable row');
  const reviewToggle = toggles[0];
  const reviewBox = findOne(reviewToggle, 'wfcheck');
  assert.equal(reviewBox.name, 'input', 'the switch is a checkbox');
  assert.equal(reviewBox.type, 'checkbox');
  assert.equal(reviewBox.checked, true, 'the box shows the stored enabled flag');
  assert.equal(reviewBox.disabled, false, 'the switch is writable while the run awaits approval');
  assert.equal(findOne(reviewToggle, 'wfopt').textContent, 'enabled',
    'the checkbox is labelled enabled');
  for (const stage of ['implement', 'test', 'fix', 'pr', 'done']) {
    assert.equal(findAll(nodeOf(panel, stage), 'wfcheck').length, 0,
      `'${stage}' is not optional, so no node carries a switch for it`);
  }

  // Stages that send no prompt show a disabled editor and say why.
  for (const stage of ['test', 'pr', 'done']) {
    const e = editorOf(panel, stage);
    assert.equal(e.ta.value, '', `${stage} has no prompt to edit`);
    assert.equal(e.ta.disabled, true, `the ${stage} editor is disabled`);
    assert.ok(findOne(e.node, 'wfnote').textContent.includes('no prompt'));
    assert.equal(e.save.disabled, true);
    assert.equal(e.reset.disabled, true);
    assert.equal(thinkingOf(e.node), null, `${stage} runs no agent, so it has no level to save`);
  }

  // -- an agent stage with no prompt has a level to save and nothing else ---
  // Save stays enabled for it, and the entry carries only the level: text for a
  // stage that ships no prompt is a 400 the node must not ask for.
  const silent = JSON.parse(JSON.stringify(workflow));
  silent.stages[0].prompt = '';
  silent.stages[0].default_prompt = '';
  const silentPanel = build(silent, awaiting);
  const silentNode = nodeOf(silentPanel, 'implement');
  const silentSave = findOne(silentNode, 'wfsave');
  const silentThinking = thinkingOf(silentNode);
  assert.equal(silentThinking.value, 'medium', 'its level select is still the stage level');
  assert.equal(silentThinking.disabled, false, 'and still writable');
  assert.equal(silentSave.disabled, false, 'Save is for the level when there is no prompt');
  assert.equal(findOne(silentNode, 'wfreset').disabled, true,
    'Reset is not: a stage with no built-in prompt has nothing to put back');
  context.calls.length = 0;
  context.apiResult = { ok: true, workflow };
  silentThinking.value = 'high';
  await silentSave.onclick();
  assert.deepEqual(JSON.parse(context.calls[context.calls.length - 1].opts.body),
    { stages: [{ stage_key: 'implement', thinking: 'high' }] },
    'an agent stage with no prompt PUTs {stage_key, thinking} and no prompt key');

  // Save: PUT with only this stage changed (a prompt edit names the stage it
  // edits and carries `prompt` plus the level its agent call will ask for).
  context.calls.length = 0;
  context.apiResult = { ok: true, workflow: (() => {
    const saved = JSON.parse(JSON.stringify(workflow));
    saved.stages[2].prompt = 'CUSTOM review {test_output}';
    saved.stages[2].thinking = 'xhigh';
    return saved;
  })() };
  review.ta.value = 'CUSTOM review {test_output}';
  reviewThinking.value = 'xhigh';
  await review.save.onclick();
  const call = context.calls[context.calls.length - 1];
  assert.equal(call.path, '/api/runs/7/workflow');
  assert.equal(call.opts.method, 'PUT');
  assert.deepEqual(JSON.parse(call.opts.body),
    { stages: [{ stage_key: 'review', prompt: 'CUSTOM review {test_output}', thinking: 'xhigh' }] },
    'only the edited stage is sent, with its prompt and its thinking level');

  // The panel is rebuilt from the workflow the server answered with.
  const live = findById(detail, 'workflow');
  assert.ok(live, 'saving refreshes the panel in place');
  assert.equal(findAll(detail, 'wfnode').length, 6, 'the refresh replaces the panel, it does not stack one');
  assert.equal(editorOf(live, 'review').ta.value, 'CUSTOM review {test_output}');
  assert.equal(findAll(live, 'wfedge').length, workflow.edges.length);
  // And it says which stage it saved, on the node the request was about.
  const savedNote = findOne(nodeOf(live, 'review'), 'wfnote');
  assert.equal(savedNote.className, 'wfnote saved');
  assert.equal(savedNote.textContent, 'saved');
  assert.equal(thinkingOf(nodeOf(live, 'review')).value, 'xhigh',
    'the redrawn select reads the level back off the server copy, not off the select');
  assert.equal(thinkingOf(nodeOf(live, 'implement')).value, 'medium',
    'and no other stage moves: one entry per stage to change');
  assert.equal(findOne(nodeOf(live, 'fix'), 'wfnote').textContent, '');
  assert.equal(findOne(nodeOf(build(workflow, awaiting), 'review'), 'wfnote').textContent, '',
    'the confirmation is shown on the panel the save rebuilt, not on every later one');

  // A refusal lands on the node's .wferr line.
  const fresh = build(workflow, awaiting);
  const second = editorOf(fresh, 'review');
  context.calls.length = 0;
  context.apiResult = null;
  context.apiError = new Error(
    "prompt for stage 'review' is missing required placeholder(s): {base}, {test_output}");
  second.ta.value = 'Review {title} only';
  await second.save.onclick();
  assert.equal(second.err.textContent,
    "prompt for stage 'review' is missing required placeholder(s): {base}, {test_output}",
    'the server says which placeholders the prompt lost, and the node shows it');
  assert.equal(second.save.disabled, false, 'the editor survives a refused edit');
  assert.equal(second.err.className, 'wferr');

  // Reset to default names only the stage.
  context.apiError = null;
  context.apiResult = { ok: true, workflow };
  await editorOf(fresh, 'fix').reset.onclick();
  const resetCall = context.calls[context.calls.length - 1];
  assert.equal(resetCall.path, '/api/runs/7/workflow/reset');
  assert.equal(resetCall.opts.method, 'POST');
  assert.deepEqual(JSON.parse(resetCall.opts.body), { stage_key: 'fix' });

  // -- the enabled checkbox: switching the optional stage off is a graph edit --
  vm.runInContext('selectedWorkflow = workflow', context);
  const togglable = build(workflow, awaiting);
  const box = findOne(nodeOf(togglable, 'review'), 'wfcheck');
  context.calls.length = 0;
  context.apiResult = { ok: true, workflow: (() => {
    const flipped = JSON.parse(JSON.stringify(workflow));
    flipped.stages[2].enabled = false;
    return flipped;
  })() };
  box.checked = false;                     // what the user clicked
  await box.onchange();
  const toggleCall = context.calls[context.calls.length - 1];
  assert.equal(toggleCall.path, '/api/runs/7/workflow');
  assert.equal(toggleCall.opts.method, 'PUT');
  assert.deepEqual(JSON.parse(toggleCall.opts.body),
    { stages: [{ stage_key: 'review', enabled: false }] },
    'the switch PUTs one stage entry, carrying enabled');

  // The panel redraws from the workflow the server answered with: the node is
  // .off and its editor is gone, because nothing is sent at a skipped stage.
  const flippedPanel = findById(detail, 'workflow');
  const flippedReview = nodeOf(flippedPanel, 'review');
  assert.ok(hasClass(flippedReview, 'off'), 'toggling off re-renders the node as .off');
  assert.equal(findOne(flippedReview, 'wfstate').textContent, 'off');
  assert.equal(findAll(flippedReview, 'wfprompt').length, 0,
    'the redraw drops the review prompt editor');
  assert.equal(findOne(flippedReview, 'wfcheck').checked, false,
    'the redrawn box reads the switch back off the server copy');
  assert.equal(findOne(flippedReview, 'wfcheck').disabled, false,
    'and it is still writable: switching a stage off is a move, not a removal');
  const offNote = findOne(flippedReview, 'wfnote');
  assert.equal(offNote.className, 'wfnote saved');
  assert.match(offNote.textContent, /switched off/);
  // Switching a stage off moves a switch, not the graph: the node, its edges and
  // every other stage are still drawn.
  assert.deepEqual(findAll(flippedPanel, 'wfnode').map((n) => n.dataset.stage),
    ['implement', 'test', 'review', 'fix', 'pr', 'done'],
    'the off stage keeps its node in the drawn pipeline');
  assert.equal(findAll(flippedPanel, 'wfarc').length, workflow.edges.length,
    'and keeps its edges');
  // Turning it back on is the same PUT with the other value.
  context.calls.length = 0;
  context.apiResult = { ok: true, workflow };
  const back = findOne(nodeOf(flippedPanel, 'review'), 'wfcheck');
  assert.equal(back.disabled, false, 'the box the redraw drew is in the user\'s hands');
  back.checked = true;
  await back.onchange();
  assert.deepEqual(JSON.parse(context.calls[context.calls.length - 1].opts.body),
    { stages: [{ stage_key: 'review', enabled: true }] },
    'the switch is a toggle, not a one-way remove');
  assert.ok(!hasClass(nodeOf(findById(detail, 'workflow'), 'review'), 'off'),
    'and the redrawn node is back in the pipeline');

  // A refusal lands on the node's .wferr line and rolls the box back.
  const stuck = build(workflow, awaiting);
  const stuckNode = nodeOf(stuck, 'review');
  const stuckBox = findOne(stuckNode, 'wfcheck');
  const stuckErr = findOne(stuckNode, 'wferr');
  context.calls.length = 0;
  context.apiResult = null;
  context.apiError = new Error(
    'run 7 is past plan review (status running): the workflow is fixed');
  stuckBox.checked = false;
  await stuckBox.onchange();
  assert.equal(stuckErr.className, 'wferr');
  assert.equal(stuckErr.textContent,
    'run 7 is past plan review (status running): the workflow is fixed',
    'the refusal is shown on the node the switch belongs to');
  assert.equal(stuckBox.checked, true,
    'a refused switch goes back to the one the server has');
  assert.equal(stuckBox.disabled, false, 'the switch still works after a refusal');
  assert.equal(findAll(stuck, 'wfnode').length, workflow.stages.length,
    'a refused switch does not redraw the graph');
  context.apiError = null;

  // -- outside awaiting_approval the editors are readonly and disabled -------
  vm.runInContext('selectedStatus = "running"', context);
  const running = build(workflow, { task_id: 5, status: 'testing' });
  assert.ok(findAll(running, 'wfmeta').some((m) => m.textContent.includes('read-only')),
    'the panel says the run is past plan review');
  for (const stage of ['implement', 'review', 'fix']) {
    const e = editorOf(running, stage);
    assert.equal(e.ta.readOnly, true, `the ${stage} editor is readonly while the run is running`);
    assert.equal(e.save.disabled, true);
    assert.equal(e.reset.disabled, true);
    assert.equal(thinkingOf(e.node).disabled, true,
      `the ${stage} level select is locked on the same gate as its prompt editor`);
  }
  assert.equal(findOne(nodeOf(running, 'review'), 'wfcheck').disabled, true,
    'so is the optional stage’s switch: a run being executed has a fixed pipeline');
  // The canvas still tells the story while it cannot be edited.
  assert.ok(hasClass(nodeOf(running, 'test'), 'active'),
    'a running run still flags the stage it is on');
  assert.equal(editorOf(running, 'review').ta.value, REVIEW_PROMPT,
    'the text stays readable when it stops being editable');
  assert.equal(thinkingOf(nodeOf(running, 'implement')).value, 'medium',
    'and so is the level each stage is set at');

  // Read-only is the panel's own gate, not a reason to draw less of the graph.
  assert.equal(findAll(running, 'wfnode').length, workflow.stages.length);
  assert.equal(findAll(running, 'wfarc').length, workflow.edges.length);
  assert.equal(findAll(running, 'wfedge').length, workflow.edges.length);

  // -- the same switch where the plan is approved ---------------------------
  // planReview lives in its own section of ui.html; run it in this context so
  // the box the user approves *with* is the one the canvas PUTs through.
  const planFrom = html.indexOf('// ---- plan review / edit / approve');
  const planTo = html.indexOf('function taskRow(');
  assert.ok(planFrom > 0 && planTo > planFrom, 'ui.html has a plan review section');
  vm.runInContext(html.slice(planFrom, planTo), context);
  vm.runInContext('selectedWorkflow = workflow', context);
  // The approve area is the awaiting-approval view, and it is the one place the
  // task says the choice should be made: put the context in that state so the
  // switches it draws are drawn under the same gate the canvas uses.
  vm.runInContext('selectedStatus = "awaiting_approval"', context);
  context.__plan = {
    id: 7, status: 'awaiting_approval', plan_test_cmd: 'pytest -q', params: {},
    tasks: [{ task_id: 1, title: 'add the flag', description: 'and a test',
              status: 'pending', iterations: 0 }],
  };
  const plan = vm.runInContext('planReview(__plan)', context);
  // A canvas edit syncs this row through the document, which is what it lives in.
  detail.appendChild(plan);
  assert.equal(findAll(plan, 'planwf').length, 1,
    'the plan-review/approve area carries the optional stages row');
  const planToggles = findAll(plan, 'wftoggle');
  assert.deepEqual(planToggles.map((r) => r.dataset.stage), ['review'],
    'the approve area shows a switch per optional stage');
  const approveBox = findOne(planToggles[0], 'wfcheck');
  assert.equal(approveBox.checked, true, 'it starts from the stored switch');
  assert.equal(approveBox.disabled, false);
  assert.equal(findOne(planToggles[0], 'wfopt').textContent, 'enabled',
    'labeled enabled, same as the canvas node');

  // Approving is what the switch is for: flipping it here PUTs the same edit and
  // redraws the canvas below to match what is about to be approved.
  context.calls.length = 0;
  context.apiResult = { ok: true, workflow: (() => {
    const off2 = JSON.parse(JSON.stringify(workflow));
    off2.stages[2].enabled = false;
    return off2;
  })() };
  approveBox.checked = false;
  await approveBox.onchange();
  const planCall = context.calls[context.calls.length - 1];
  assert.equal(planCall.path, '/api/runs/7/workflow');
  assert.equal(planCall.opts.method, 'PUT');
  assert.deepEqual(JSON.parse(planCall.opts.body),
    { stages: [{ stage_key: 'review', enabled: false }] },
    'the approve-area switch PUTs the same {stage_key, enabled} edit');
  const canvas = findById(detail, 'workflow');
  assert.ok(hasClass(nodeOf(canvas, 'review'), 'off'),
    'and the canvas is redrawn with the review stage off before approving');
  assert.equal(findAll(canvas, 'wfprompt').length, workflow.stages.length - 1,
    'every stage that still runs keeps its editor, the switched-off one loses it');
  assert.deepEqual(findAll(canvas, 'wfnode').filter((n) => thinkingOf(n)).map((n) => n.dataset.stage),
    ['implement', 'fix'],
    'the same for its level select: a stage this run switched off has no level to pick');

  // The switch next to Approve has to still be a switch after it is used. The
  // canvas box is thrown away by the redraw that answers its PUT, but this box
  // is outside `#workflow`: a box left disabled here would make review a stage
  // the user can only turn off from the approve area, and could only turn back
  // on by reloading the run.
  assert.equal(approveBox.checked, false, 'it keeps the value the user set');
  assert.equal(approveBox.disabled, false,
    'a successful switch leaves the approve-area box writable, not spent');

  // So review can be switched back on from where it was switched off.
  context.calls.length = 0;
  context.apiResult = { ok: true, workflow };   // the server's copy has review back on
  approveBox.checked = true;
  await approveBox.onchange();
  assert.deepEqual(JSON.parse(context.calls[context.calls.length - 1].opts.body),
    { stages: [{ stage_key: 'review', enabled: true }] },
    'switching it back on PUTs the same {stage_key, enabled} edit');
  const backOn = findById(detail, 'workflow');
  assert.ok(!hasClass(nodeOf(backOn, 'review'), 'off'),
    'the canvas node comes back into the pipeline');
  assert.equal(findAll(nodeOf(backOn, 'review'), 'wfprompt').length, 1,
    'with its prompt editor back');
  assert.equal(thinkingOf(nodeOf(backOn, 'review')).value, 'high',
    'and its level select, opened on the level the server holds');
  assert.equal(approveBox.checked, true);
  assert.equal(approveBox.disabled, false, 'and the approve-area switch is still in hand');

  // A refusal in the approve area: say why, roll back, and keep the switch usable.
  context.calls.length = 0;
  context.apiError = new Error(
    'run 7 is past plan review (status running): the workflow is fixed');
  approveBox.checked = false;
  await approveBox.onchange();
  const planErr = findOne(plan, 'wferr');
  assert.equal(planErr.className, 'wferr');
  assert.equal(planErr.textContent,
    'run 7 is past plan review (status running): the workflow is fixed',
    'the approve area shows the server\'s refusal');
  assert.equal(approveBox.checked, true, 'a refused approve-area switch rolls back');
  assert.equal(approveBox.disabled, false, 'and stays usable after the refusal');
  assert.equal(findAll(nodeOf(findById(detail, 'workflow'), 'review'), 'wfprompt').length, 1,
    'a refused approve-area switch does not redraw the canvas');
  context.apiError = null;

  // The lock is only for the request in flight: the box is the same one, handed
  // back when the answer lands.
  let settle;
  context.apiResult = new Promise((resolve) => { settle = resolve; });
  context.calls.length = 0;
  approveBox.checked = false;
  const pending = approveBox.onchange();
  assert.equal(approveBox.disabled, true, 'one PUT at a time from one box');
  const offAgain = JSON.parse(JSON.stringify(workflow));
  offAgain.stages[2].enabled = false;
  settle({ ok: true, workflow: offAgain });
  await pending;
  assert.equal(approveBox.disabled, false, 'and unlocked when the answer lands');
  assert.equal(approveBox.checked, false, 'with the switch the server took');
  context.apiResult = { ok: true, workflow };

  // The other end of the same switch: flipping the node's box has to re-check
  // the approve-area box off the server's copy (that is `wfSyncPlanToggles`),
  // rather than leave the two boxes disagreeing while the plan is approved.
  const nodeNow = nodeOf(findById(detail, 'workflow'), 'review');
  const nodeBox = findOne(nodeNow, 'wfcheck');
  assert.equal(nodeBox.checked, false, 'the node shows the switch the approve area moved');
  nodeBox.checked = true;
  context.calls.length = 0;
  await nodeBox.onchange();
  assert.deepEqual(JSON.parse(context.calls[context.calls.length - 1].opts.body),
    { stages: [{ stage_key: 'review', enabled: true }] },
    'the node box PUTs the same edit the approve area does');
  assert.equal(approveBox.checked, true,
    'a switch moved on the canvas is mirrored next to Approve from the server copy');
  assert.equal(approveBox.disabled, false, 'mirrored, not left disabled');
  assert.ok(!hasClass(nodeOf(findById(detail, 'workflow'), 'review'), 'off'),
    'and the canvas is redrawn with review back in the pipeline');

  console.log('Workflow canvas checks passed.');
})().catch((error) => { console.error(error); process.exitCode = 1; });
