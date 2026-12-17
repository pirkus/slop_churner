// The run's workflow as a canvas: a node per stage, a labelled arrow per edge,
// each stage's instructions editable on the node they belong to, the node's own name
// editable as text (its key is only shown, because history is filed under it), an
// 'enabled' checkbox on the stage the graph marks optional, a + on every transition
// that opens the form for inserting a stage into it, a '+ before' on every stage but
// the terminal that opens the same form for landing a stage in front of it, the
// outcome word on every arrow as the handle for moving that transition to another
// stage, and a Remove on a stage the run added — editable while the run awaits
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

// -- the styling the panel's classes are the hook for ------------------------
for (const [needle, why] of [
  ['.wfnode.active {', 'a hook to flag the stage the run is on'],
  ['.wfnode.failed {', 'a hook for the stage a task failed on'],
  ['.wfnode.off {', 'a hook for a stage the graph skips'],
  ['.wfnode.terminal {', 'a distinct style for the terminal stage'],
  ['textarea.wfprompt', 'the per-stage prompt editor'],
  ['.wfnode .wfbuttons', 'the Save / Reset to default row'],
  ['.wftoggle {', 'the enabled switch an optional stage carries'],
  ['.wferr {', 'the line a 400/409 is shown on'],
  ['.wfhint {', 'the hint that says what an editable canvas offers'],
  ['.wfsvg .wfadd {', 'the + a transition carries so a stage can be inserted into it'],
  ['.wfaddform {', 'the form that names the new stage, its kind and its instructions'],
  ['.wfsvg .wfarc .wfelabel.aimable {', 'the outcome word that opens "move this transition"'],
  ['.wfaimform {', 'the form that re-aims one transition at another stage'],
  ['.wfnode .wfnodehead input.wflabel {', 'the node name an editable canvas lets you change'],
  ['.wfnode .wfbuttons button.wfbefore {', 'the "insert a stage in front of this one" button'],
  ['.wfnode .wfbuttons button.wfremove {', 'the Remove a stage the run added carries'],
  ['.planwf {', 'the same switch, in the plan-review/approve area'],
  ['.wfnote.wfpanelnote {', 'the confirmation a panel has no node for (a removed stage)'],
  ['.pill.working {', 'the pill of a stage the shipped pipeline has no status name for'],
  ['body.live .pill.working {', 'and it pulses while the run is live, like every other live status'],
]) {
  assert.ok(html.includes(needle), `ui.html is missing ${needle} (${why})`);
}
assert.match(html, /\.wfsvg \.wfarc\.pass \.wfpath[^}]*var\(--green\)/,
  'a pass edge must be drawn green');
assert.match(html, /\.wfsvg \.wfarc\.fail \.wfpath[^}]*var\(--red\)/,
  'a fail edge must be drawn red');
assert.match(html, /\.wfedge\.fail \.wfout[^}]*var\(--red\)/,
  'the legend must colour a fail row red');
assert.ok(/function wfAddForm\(workflow, spot\)/.test(source)
  && /JSON\.stringify\(\{ add_stage: stage \}\)/.test(source),
  'a transition\'s + opens a form PUTing one add_stage operation');
assert.ok(/function wfAimForm\(workflow, edge\)/.test(source)
  && /JSON\.stringify\(\{ set_edge: \{ source: edge\.source, outcome: edge\.outcome, target \} \}\)/.test(source),
  'an arrow\'s outcome word opens a form PUTing one set_edge operation');
assert.ok(/function wfBeforeButton\(stage\)/.test(source)
  && /wfOpenAddStage\(\{ before: stage\.stage_key \}\)/.test(source),
  'a stage node offers inserting a stage in front of it');
assert.ok(/function wfRenameStage\(stage, input, errEl\)/.test(source)
  && /JSON\.stringify\(\{ stages: \[\{ stage_key: stage\.stage_key, label: name \}\] \}\)/.test(source),
  'a node\'s name saves as one stage entry carrying `label`');
assert.ok(/if \(spot\.before\) stage\.before = spot\.before;\n  else \{ stage\.source = spot\.source; stage\.outcome = spot\.outcome; \}/.test(source),
  'one add_stage operation says where it goes: a transition to split or a stage to precede');
assert.ok(/function wfRemoveButton\(stage, errEl\)/.test(source)
  && /JSON\.stringify\(\{ remove_stage: stage\.stage_key \}\)/.test(source),
  'a stage the run added carries a button PUTing one remove_stage operation');
assert.ok(/if \(editable && s\.optional && !s\.is_default\)/.test(source),
  'only a stage this run added is offered the way to take it out');
assert.ok(/wfAfterGraphEdit\(r, stage\.stage_key,\s*\n\s*`removed \$\{stage\.stage_key\}: the transitions that led to it now lead on through`\);/.test(source),
  'the Remove confirmation is one template literal, not one that ran into a newline');
assert.ok(/const gone = wfSaved && !stages\.some\(\(s\) => s\.stage_key === wfSaved\.key\)/.test(source)
  && /className = "wfnote saved wfpanelnote"/.test(source),
  'a saved-confirmation whose stage the panel no longer has a node for is still drawn');
assert.ok(/pin: \(key\) => \{ wfPinned = key; paint\(key\); \}/.test(source),
  'pinning a neighbourhood is an operation of its own, so a redraw can re-apply it');
assert.ok(/toggle: \(key\) => \{\s*\n\s*if \(wfPinned === key\) \{ wfPinned = null; paint\(null\); \}/.test(source),
  'and the click that lets go unpaints what it unpinned');
assert.ok(/if \(wfPinned && stages\.some\(\(s\) => s\.stage_key === wfPinned\)\) focus\.pin\(wfPinned\);\s*\n\s*else wfPinned = null;/.test(source),
  'a redraw re-pins on the canvas it just built, and drops a pin on a stage the graph no longer has');

// Which task the canvas follows, and which stage on it it flags, with a status
// (`working`) that says "a stage is running" without naming one.
assert.ok(/const WF_WORKING = "working"/.test(source)
  && /function wfRunning\(task\)/.test(source)
  && /tasks\.find\(\(t\) => wfRunning\(t\)\)/.test(source),
  'a `working` task counts as the run standing on a stage, so canvasTask follows it');
assert.ok(/function wfActiveKey\(task\)/.test(source)
  && /const activeKey = wfActiveKey\(task\);/.test(source),
  'one function answers which stage of the followed task the canvas flags');
assert.ok(/function wfSetFlagged\(task\)/.test(source)
  && /const kept = task && selectedWorkflowTask[\s\S]{0,400}key === selectedActiveKey/.test(source),
  'the canvas redraws when the stage it flagged moves, not only when the status does');
assert.ok(/function wfNoteLiveStage\(taskId, stage\)/.test(source),
  'the stage a running task is on is recorded from the events that name it');
assert.ok(/function wfLiveStageEvent\(data, tasks\)/.test(source),
  'what a live event that names a stage does to the canvas is one function, not two call sites');
assert.ok(/name === "agent_output"[\s\S]{0,700}wfLiveStageEvent\(data, selectedTasks\)/.test(html)
  && /name === "step"[\s\S]{0,500}wfLiveStageEvent\(data, selectedTasks\)/.test(html),
  'a streamed line and the step the runner reports both go through it — the stage streaming, and a '
  + 'stage that streams nothing, reach the canvas the same way');
assert.ok(/name\.oninput = \(\) => \{ if \(!keyInput\.dataset\.touched\)/.test(source),
  'the stage key is shown as the slug of its name, and the user may still change it');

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
const REVIEW_PROMPT = 'Review {title} ({task_id}) against {base}; tests:\n{test_output}';
const workflow = {
  entry: 'implement',
  terminal: 'done',
  stages: [
    { stage_key: 'implement', label: 'Implement', handler: 'run_agent', template_key: 'implement',
      optional: false, is_default: true, enabled: true, position: 0,
      prompt: 'Build {title} ({task_id}): {description}', default_prompt: 'Build {title} ({task_id}): {description}' },
    { stage_key: 'test', label: 'Tests', handler: 'run_tests', template_key: null,
      optional: false, is_default: true, enabled: true, position: 1, prompt: '', default_prompt: '' },
    { stage_key: 'review', label: 'Self-review', handler: 'run_agent', template_key: 'review',
      optional: true, is_default: true, enabled: true, position: 2, prompt: REVIEW_PROMPT, default_prompt: REVIEW_PROMPT },
    { stage_key: 'fix', label: 'Fix', handler: 'run_agent', template_key: 'fix',
      optional: false, is_default: true, enabled: true, position: 3,
      prompt: 'Repair {title} at {stage} (iteration {iteration}): {error}', default_prompt: 'Repair {title} at {stage} (iteration {iteration}): {error}' },
    { stage_key: 'pr', label: 'PR merge', handler: 'open_pr', template_key: null,
      optional: false, is_default: true, enabled: true, position: 4, prompt: '', default_prompt: '' },
    { stage_key: 'done', label: 'Done', handler: '', template_key: null,
      optional: false, is_default: true, enabled: true, position: 5, prompt: null, default_prompt: null },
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

const awaiting = { task_id: 1, status: 'pending' };   // nothing running yet

// -- the canvas: a node per stage, in position order -------------------------
{
  const panel = build(workflow, awaiting);
  assert.equal(panel.id, 'workflow', 'the panel needs an id so an edit can refresh it in place');
  assert.deepEqual(findAll(panel, 'wfnode').map((n) => n.dataset.stage),
    ['implement', 'test', 'review', 'fix', 'pr', 'done'],
    'one .wfnode per stage, in position order');
  const implement = nodeOf(panel, 'implement');
  assert.equal(findOne(implement, 'wflabel').value, 'Implement',
    'an editable node names itself through an input');
  assert.equal(findOne(implement, 'wflabel').className.includes('wfrename'), true,
    'and the input is the rename one, not the prompt editor');
  assert.equal(findOne(implement, 'wflabel').maxLength, 120,
    'the rename field stops at the length the store refuses a label longer than');
  assert.equal(findOne(implement, 'wfkey').textContent, 'implement');
  // the chain a task walks reads left→right, and the rework stage wraps to the lane under it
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
  assert.ok(findOne(panel, 'wfhint').textContent.includes('inserts a stage'),
    'the panel says an arrow can be split by a new stage');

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

// -- the flow layout: the chain a task walks is one row, the rework lane is under it
// 'flow' is the default because a position-ordered grid draws `fix` wherever the
// counter happened to reach, so the arrows that send work back to it have to cross
// the picture to get there. The pass chain is what the graph *means*.
{
  const panel = build(workflow, awaiting);
  const box = (stage) => {
    const n = nodeOf(panel, stage);
    return { left: px(n.style.left), top: px(n.style.top) };
  };
  const chain = ['implement', 'test', 'review', 'pr', 'done'].map(box);
  assert.deepEqual(chain.map((b) => b.top), chain.map(() => chain[0].top),
    'the stages a task reaches by passing are drawn along one row');
  for (let i = 1; i < chain.length; i++) {
    assert.ok(chain[i].left > chain[i - 1].left,
      'that row reads in the order `pass` leads, not in the order the stages were listed');
  }
  const fix = box('fix');
  assert.ok(fix.top > chain[0].top, 'a stage the graph reaches only by failing is drawn under that row');
  assert.ok(fix.left >= box('test').left && fix.left <= box('pr').left,
    'and in the columns of the gates that hand work to it, not at the far end of the canvas');

  const arcs = findAll(panel, 'wfarc');
  const arcOf = (s, t) => arcs.find((a) => a.attrs['data-source'] === s && a.attrs['data-target'] === t);
  const pathOf = (arc) => arc.children.find((c) => c.name === 'path').attrs.d;
  const nums = (arc) => (pathOf(arc).match(/-?\d+(\.\d+)?/g) || []).map(Number);
  const bottom = Math.max(...findAll(panel, 'wfnode').map((n) => px(n.style.top) + vm.runInContext('WF_NODE_H', context)));

  // Only the arrows that run against the flow go around the picture; a gate that
  // fails into the rework lane just bends down into it.
  assert.ok(hasClass(arcOf('fix', 'test'), 'wfloop'), 'the loop’s return leg is drawn as a loop');
  assert.ok(Math.max(...nums(arcOf('fix', 'test')).filter((_, i) => i % 2 === 1)) > bottom,
    'and it travels below every node instead of cutting back through them');
  for (const from of ['test', 'review', 'pr']) {
    assert.ok(!hasClass(arcOf(from, 'fix'), 'wfloop'),
      `the ${from} → fix arrow goes down into the rework lane rather than around the graph`);
  }

  // Three gates fail into one stage. Their arrowheads have to land at three
  // different points on it, or the picture looks like one line splitting for no
  // reason (see wfFan).
  const ends = ['test', 'review', 'pr'].map((from) => {
    const n = nums(arcOf(from, 'fix'));
    return { x: n[n.length - 2], y: n[n.length - 1] };
  });
  assert.equal(new Set(ends.map((e) => e.y)).size, 1,
    'the arrows that hand work to fix all arrive at the side of it they come from');
  assert.equal(new Set(ends.map((e) => e.x)).size, 3,
    'and each lands at its own point along that side, not stacked on one port');

  // The outcome word sits on a plate of the panel's own colour so it stays
  // readable where arrows cross under it.
  for (const arc of arcs) {
    assert.equal((arc.children || []).filter((c) => c.name === 'rect').length, 1,
      'every arrow carries the plate its outcome word is written on');
  }

  // What the drawing means, spelled out under it.
  const keyrow = findOne(panel, 'wfkeyrow');
  assert.ok(findAll(keyrow, 'wfkeyitem').length >= 4,
    'the panel says what colour, weight and dash stand for');
  for (const needle of ['.wfsvg .wfband', '.wfsvg .wfarc.spine .wfpath',
                        '.wfsvg .wfarc.wfloop .wfpath', '.wfsvg .wfplate',
                        '.wfsvg .wfarc[data-walked] .wfpath', '.wftools', '.wfzoom',
                        '.wfkeyrow', '.wfnode[data-visited]::after',
                        '.wfcanvas[data-focus] .wfarc:not([data-lit])']) {
    assert.ok(html.includes(needle), `ui.html is missing ${needle} (the styling the new canvas draws with)`);
  }
}

// -- the order layout is one button away, not gone --------------------------
{
  vm.runInContext('selectedWorkflow = workflow', context);
  vm.runInContext('selectedWorkflowTask = { task_id: 1, status: "pending" }', context);
  const panel = findAll(detail, 'workflow')[0] || build(workflow, awaiting);
  const tools = findOne(panel, 'wftools');
  const buttons = tools.children.filter((c) => c.name === 'button');
  const named = (label) => buttons.find((b) => b.textContent === label);
  for (const label of ['flow', 'order', 'fit', '1:1', '+', '−']) {
    assert.ok(named(label), `the canvas has no ${label} control`);
  }

  const canvas = findOne(panel, 'wfcanvas');
  const zoombox = findOne(panel, 'wfzoom');
  const readout = findOne(panel, 'wfzoomlevel');
  const scale = () => parseFloat(/scale\(([-\d.]+)\)/.exec(canvas.style.transform)[1]);
  assert.equal(readout.textContent, '100%', 'the canvas starts drawn at its own size');
  named('+').onclick();
  assert.ok(scale() > 1, '+ draws the graph bigger');
  named('−').onclick();
  named('1:1').onclick();
  assert.equal(scale(), 1, '1:1 gives the editors their full size back');
  // A canvas wider than the panel is only worth having if it arrives fitted to it.
  const own = px(canvas.style.width);
  const scroll = findOne(panel, 'wfscroll');
  scroll.clientWidth = 600;
  named('fit').onclick();
  assert.ok(scale() < 1 && scale() * own <= 600,
    'fit shrinks a canvas too wide for the box it is drawn in');
  assert.ok(px(zoombox.style.width) <= 600,
    'and the box is sized to the scaled canvas, since a transform changes no layout size');
  delete scroll.clientWidth;
  named('1:1').onclick();

  named('order').onclick();
  const grid = findById(detail, 'workflow');
  assert.notEqual(grid, panel, 'switching layout redraws the canvas');
  const boxes = findAll(grid, 'wfnode').map((n) => ({
    stage: n.dataset.stage, left: px(n.style.left), top: px(n.style.top),
  }));
  assert.deepEqual(boxes.map((b) => b.stage), ['implement', 'test', 'review', 'fix', 'pr', 'done'],
    'order mode still hands the nodes to the DOM in `position` order');
  assert.ok(boxes[3].top > boxes[0].top && boxes[3].left === boxes[0].left,
    'the way this canvas used to be drawn: rows of WF_ORDER_COLS stages, left to right');
  assert.equal(new Set(boxes.slice(0, 3).map((b) => b.top)).size, 1, 'wrapped rows, not one long row');
  named('flow').onclick();
  assert.equal(vm.runInContext('wfMode', context), 'flow', 'and back again');
}

// -- what this task already walked is drawn as walked -----------------------
{
  vm.runInContext('wfTrailMemo.clear()', context);
  vm.runInContext(`wfNoteTranscript([
    { key: '1:implement' }, { key: '1:test' }, { key: '1:fix' },
    { key: '1:test' }, { key: '1:fix' }, { key: '1:test' },
    { key: '1:fix' }, { key: '1:test' }])`, context);
  const panel = build(workflow, { task_id: 1, status: 'failed' });
  const arcs = findAll(panel, 'wfarc');
  const arcOf = (s, t) => arcs.find((a) => a.attrs['data-source'] === s && a.attrs['data-target'] === t);
  assert.equal(arcOf('implement', 'test').dataset.walked, '1', 'the step it took once is marked');
  assert.equal(arcOf('test', 'fix').dataset.walked, '3', 'the loop it came back through is counted');
  assert.equal(arcOf('fix', 'test').dataset.walked, '3', 'including the way back each time');
  assert.equal(arcOf('pr', 'done').dataset.walked, undefined, 'an arrow it never took is not');
  const badge = arcOf('test', 'fix').children.filter((c) => c.name === 'text').map((t) => t.textContent);
  assert.ok(badge.includes('fail'), 'the arrow is still labelled with its outcome');
  assert.ok(badge.includes('x3'), 'and says how many times this task travelled it');
  assert.deepEqual(findAll(panel, 'wfnode').filter((n) => n.dataset.visited === '1').map((n) => n.dataset.stage),
    ['implement', 'test', 'fix'],
    'the stages the task ran are drawn apart from the stages that merely exist');
  const rows = findAll(panel, 'wfedge');
  const rowOf = (s, t) => rows.find((r) => findOne(r, 'wfind').textContent === `${s} → ${t}`);
  assert.equal(rowOf('test', 'fix').dataset.walked, '3');
  assert.equal(findOne(rowOf('test', 'fix'), 'wftimes').textContent, 'x3', 'the same count, in the list of transitions');
  assert.equal(findAll(rowOf('pr', 'done'), 'wftimes').length, 0, 'a transition it never took carries no count');
  assert.equal(findOne(nodeOf(panel, 'test'), 'wfstate').textContent, 'failed here',
    'walking a stage does not unflag the stage it failed on');
  vm.runInContext('wfTrailMemo.clear()', context);
}

// -- hovering a stage holds its edges lit -----------------------------------
{
  const panel = build(workflow, awaiting);
  const canvas = findOne(panel, 'wfcanvas');
  const test = nodeOf(panel, 'test');
  const litArcs = () => findAll(panel, 'wfarc').filter((a) => a.dataset.lit === '1')
    .map((a) => `${a.attrs['data-source']}->${a.attrs['data-target']}`).sort();
  test.listeners.mouseenter();
  assert.equal(canvas.dataset.focus, 'test', 'the canvas knows what it is looking at');
  assert.deepEqual(litArcs(), ['fix->test', 'implement->test', 'test->fix', 'test->review'],
    'the arrows this stage is on stay lit while its neighbours fall back');
  assert.deepEqual(findAll(panel, 'wfnode').filter((n) => n.dataset.lit === '1').map((n) => n.dataset.stage).sort(),
    ['fix', 'implement', 'review', 'test'], 'including the stages on the other end of them');
  test.listeners.mouseleave();
  assert.equal(canvas.dataset.focus, undefined, 'and the whole graph comes back when the mouse leaves');
  assert.deepEqual(litArcs(), []);
  findOne(test, 'wfkey').listeners.click();
  test.listeners.mouseleave();
  assert.equal(canvas.dataset.focus, 'test', 'clicking the key pins that neighbourhood open');
  assert.deepEqual(litArcs(), ['fix->test', 'implement->test', 'test->fix', 'test->review']);
  findOne(test, 'wfkey').listeners.click();
  assert.equal(vm.runInContext('wfPinned', context), null, 'clicking it again lets go');
  assert.equal(canvas.dataset.focus, undefined, 'and letting go dims the picture back to normal');
  assert.deepEqual(litArcs(), []);
}

// -- ... and a pin survives the redraws an edit causes ---------------------
// Every prompt save, graph edit, toggle or stage change rebuilds the canvas. Re-applying the pin
// with `toggle` unpinned it while leaving the picture lit, so the reader's pinned loop was gone
// the moment anything changed, and the next hover dimmed the graph they were still looking at.
{
  const arcs = (root) => findAll(root, 'wfarc').filter((a) => a.dataset.lit === '1')
    .map((a) => `${a.attrs['data-source']}->${a.attrs['data-target']}`).sort();
  const litStages = (root) => findAll(root, 'wfnode').filter((n) => n.dataset.lit === '1')
    .map((n) => n.dataset.stage).sort();
  const draw = () => vm.runInContext('(refreshWorkflow(), $("workflow"))', context);

  vm.runInContext('selectedWorkflow = workflow; selectedWorkflowTask = { task_id: 1, status: "pending" };'
    + ' selectedActiveKey = null; wfPinned = null;', context);
  const panel = draw();
  assert.ok(findOne(panel, 'wfhint').textContent.includes('keep them lit through a save or an edit'),
    'the canvas says out loud that the pin is held through the redraws an edit causes');
  findOne(nodeOf(panel, 'test'), 'wfkey').listeners.click();
  assert.equal(vm.runInContext('wfPinned', context), 'test', 'the key pins the neighbourhood');

  const redrawn = draw();
  assert.notEqual(redrawn, panel, 'a redraw really replaces the canvas');
  assert.equal(vm.runInContext('wfPinned', context), 'test', 'and the pin survives it');
  assert.equal(findOne(redrawn, 'wfcanvas').dataset.focus, 'test',
    're-applied to the canvas that was just built, not the one it replaced');
  assert.deepEqual(arcs(redrawn), ['fix->test', 'implement->test', 'test->fix', 'test->review'],
    'the same arrows are lit on the new canvas as were lit on the old');
  assert.deepEqual(litStages(redrawn), ['fix', 'implement', 'review', 'test'],
    'and the same stages');

  nodeOf(redrawn, 'review').listeners.mouseenter();
  assert.deepEqual(arcs(redrawn), ['fix->test', 'implement->test', 'test->fix', 'test->review'],
    'hovering another stage does not move a pinned picture');
  nodeOf(redrawn, 'review').listeners.mouseleave();
  assert.deepEqual(arcs(redrawn), ['fix->test', 'implement->test', 'test->fix', 'test->review'],
    'nor does the mouse leaving one');

  findOne(nodeOf(redrawn, 'test'), 'wfkey').listeners.click();
  assert.equal(vm.runInContext('wfPinned', context), null, 'the key still lets go');
  assert.equal(findOne(redrawn, 'wfcanvas').dataset.focus, undefined,
    'and letting go unpaints, instead of leaving a dimmed graph with nothing pinned');
  assert.deepEqual(arcs(redrawn), []);

  // A pin on a stage this graph no longer has is dropped rather than held: keeping it would set
  // `data-focus` with nothing lit, which is the whole canvas dimmed for no reason.
  const lost = JSON.parse(JSON.stringify(workflow));
  lost.stages = lost.stages.filter((s) => s.stage_key !== 'review');
  lost.edges = lost.edges.filter((e) => e.source !== 'review' && e.target !== 'review');
  vm.runInContext('wfPinned = null;', context);
  findOne(nodeOf(draw(), 'review'), 'wfkey').listeners.click();
  assert.equal(vm.runInContext('wfPinned', context), 'review', 'pinned on review');
  context.__lost = lost;
  vm.runInContext('selectedWorkflow = __lost;', context);
  const after = draw();
  assert.equal(vm.runInContext('wfPinned', context), null,
    'a pin on a stage the graph lost is dropped, not carried into the new drawing');
  assert.equal(findOne(after, 'wfcanvas').dataset.focus, undefined,
    'so the new canvas is not left dimmed with nothing lit');
  assert.deepEqual(litStages(after), []);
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

// -- a `working` task: the status that names no stage ----------------------
// `Status.WORKING` is what the runner marks a stage the shipped pipeline has no status of its
// own for (a stage a run added has a key of its own, so no status-to-stage map can name it).
// It is a live status, so the canvas has to follow the task and flag the node of the stage it
// is on — and the only thing that names that stage is what the run itself emitted.
{
  const graph = JSON.parse(JSON.stringify(workflow));
  graph.stages.splice(2, 0, {
    stage_key: 'lint', label: 'Lint gate', handler: 'run_agent', template_key: 'review',
    optional: true, is_default: false, enabled: true, position: 2,
    prompt: REVIEW_PROMPT, default_prompt: REVIEW_PROMPT,
  });
  graph.stages.forEach((s, i) => { s.position = i; });
  graph.edges = graph.edges.filter((e) => !(e.source === 'test' && e.outcome === 'pass'));
  graph.edges.push({ source: 'test', outcome: 'pass', target: 'lint' },
    { source: 'lint', outcome: 'pass', target: 'review' },
    { source: 'lint', outcome: 'fail', target: 'fix' });

  vm.runInContext('wfStageMemo.clear(); wfTrailMemo.clear();', context);
  assert.equal(vm.runInContext('wfRunning({ task_id: 1, status: "working" })', context), true,
    'a `working` task is the runner standing on a stage');
  assert.equal(vm.runInContext('wfRunning({ task_id: 1, status: "done" })', context), false,
    'a finished one is not');
  assert.equal(vm.runInContext(
    'canvasTask([{ task_id: 1, status: "failed" }, { task_id: 2, status: "working" }]).task_id',
    context), 2,
    'a live task is followed in preference to one that already failed');
  assert.equal(vm.runInContext('wfActiveKey({ task_id: 1, status: "working" })', context), null,
    'with nothing in the run\'s records there is no stage to flag');

  vm.runInContext('wfNoteLiveStage(2, "lint")', context);
  assert.equal(vm.runInContext('wfActiveKey({ task_id: 2, status: "working" })', context), 'lint',
    'the stage a `working` task is on comes from what the run emitted');

  const panel = build(graph, { task_id: 2, status: 'working' });
  const lint = nodeOf(panel, 'lint');
  assert.ok(hasClass(lint, 'active'), 'the node of the stage actually running is flagged');
  assert.ok(!hasClass(lint, 'failed'), 'a live stage is not a failure');
  assert.equal(findOne(lint, 'wfstate').textContent, 'here', 'the node says the run is on it');
  assert.deepEqual(findAll(panel, 'wfnode').filter((n) => hasClass(n, 'active'))
    .map((n) => n.dataset.stage), ['lint'], 'and exactly one node is flagged');
  assert.equal(findOne(nodeOf(panel, 'test'), 'wfstate').textContent, '',
    'the stage before it is not still marked as the run sitting there');

  // Walking from one `working` stage into the next must move the node even though the task's
  // status never changed — which is why the flagged stage is kept alongside the flagged task.
  const realRefresh = vm.runInContext('refreshWorkflow', context);
  context.refreshes = 0;
  context.refreshWorkflow = () => { context.refreshes += 1; };
  vm.runInContext('selectedWorkflowTask = null; selectedActiveKey = null;', context);
  vm.runInContext('wfFlagTask({ task_id: 2, status: "working" })', context);
  assert.equal(context.refreshes, 1, 'flagging a working task draws it once');
  vm.runInContext('wfFlagTask({ task_id: 2, status: "working" })', context);
  assert.equal(context.refreshes, 1, 'the same task on the same stage redraws nothing');
  vm.runInContext('wfNoteLiveStage(2, "review")', context);
  vm.runInContext('wfFlagTask({ task_id: 2, status: "working" })', context);
  assert.equal(context.refreshes, 2,
    'the same status on another stage redraws the canvas');
  context.refreshWorkflow = realRefresh;
  assert.equal(vm.runInContext('selectedActiveKey', context), 'review',
    'and the canvas now holds the stage it redrew for');

  // The live events themselves, one level closer to the server: an `agent_output` line and a
  // `step` both arrive as `{task_id, stage, …}` and both are handed to `wfLiveStageEvent`, which
  // files the stage and re-flags the task the canvas follows. Executed, because these are the two
  // records a `working` task's node is drawn from.
  vm.runInContext('wfStageMemo.clear(); wfTrailMemo.clear();', context);
  context.refreshes = 0;
  context.refreshWorkflow = () => { context.refreshes += 1; };
  vm.runInContext('selectedWorkflowTask = null; selectedActiveKey = null;', context);
  const tasks = [{ task_id: 1, status: 'done' }, { task_id: 2, status: 'working' }];
  const streamed = vm.runInContext('wfLiveStageEvent', context)({ task_id: 2, stage: 'lint',
    line: 'checking' }, tasks);
  assert.equal(streamed && streamed.task_id, 2,
    'a streamed line names the task the canvas is following');
  assert.equal(context.refreshes, 1,
    'and it draws the canvas, because that task was not flagged as being on `lint` before');
  vm.runInContext('wfLiveStageEvent({ task_id: 2, stage: "lint", line: "still checking" }, ' +
    '[{ task_id: 1, status: "done" }, { task_id: 2, status: "working" }])', context);
  assert.equal(context.refreshes, 1,
    'the next line of the same stage costs no redraw');
  vm.runInContext('wfLiveStageEvent({ task_id: 2, stage: "review" }, ' +
    '[{ task_id: 1, status: "done" }, { task_id: 2, status: "working" }])', context);
  assert.equal(context.refreshes, 2,
    'the first line of the next stage does: the node moves with the run');
  vm.runInContext('wfLiveStageEvent({ task_id: 2, stage: "review" }, ' +
    '[{ task_id: 1, status: "done" }, { task_id: 2, status: "working" }])', context);
  assert.equal(vm.runInContext('selectedActiveKey', context), 'review',
    'and the canvas holds the stage the events moved it to');
  vm.runInContext('wfLiveStageEvent({ label: "planning", line: "thinking" }, ' +
    '[{ task_id: 1, status: "planning" }])', context);
  assert.equal(vm.runInContext('wfActiveKey({ task_id: 1, status: "planning" })', context), null,
    'an event that names no stage files nothing and flags nothing — run-level output is not a stage');
  assert.equal(vm.runInContext('wfLiveStageEvent(null, [])', context), null,
    'and an event with no payload is not an error either');
  context.refreshWorkflow = realRefresh;
}

// -- ... unless the task itself says where it is ------------------------------
// `Task.current_stage`, written by the runner at the start of every stage and cleared at the
// terminal one: the one record that names a stage of *this run's* pipeline, where a status names
// either no stage (`working`) or a shipped one this run may not even have. It is the first answer;
// everything above is what a payload without it falls back to.
{
  const graph = JSON.parse(JSON.stringify(workflow));
  graph.stages.splice(2, 0, {
    stage_key: 'lint', label: 'Lint gate', handler: 'run_agent', template_key: 'review',
    optional: true, is_default: false, enabled: true, position: 2,
    prompt: REVIEW_PROMPT, default_prompt: REVIEW_PROMPT,
  });
  graph.stages.forEach((s, i) => { s.position = i; });
  graph.edges = graph.edges.filter((e) => !(e.source === 'test' && e.outcome === 'pass'));
  graph.edges.push({ source: 'test', outcome: 'pass', target: 'lint' },
    { source: 'lint', outcome: 'pass', target: 'review' },
    { source: 'lint', outcome: 'fail', target: 'fix' });

  vm.runInContext('wfStageMemo.clear(); wfTrailMemo.clear();', context);
  context.__graph = graph;                                  // the pipeline the canvas is drawing:
  vm.runInContext('selectedWorkflow = __graph;', context);  // what a task's stage key is matched
                                                            // against
  assert.equal(vm.runInContext(
    'wfActiveKey({ task_id: 2, status: "working", current_stage: "lint" })', context), 'lint',
    'a task that names its own stage needs nothing else in the run\'s records');

  vm.runInContext('wfNoteLiveStage(2, "review")', context);   // the records say something else
  assert.equal(vm.runInContext(
    'wfActiveKey({ task_id: 2, status: "working", current_stage: "lint" })', context), 'lint',
    'and it is answered with the stage the runner named, not the one that streamed last');

  const panel = build(graph, { task_id: 2, status: 'working', current_stage: 'review' });
  assert.deepEqual(findAll(panel, 'wfnode').filter((n) => hasClass(n, 'active'))
    .map((n) => n.dataset.stage), ['review'],
    'the node drawn is the one the task says it is on');
  assert.equal(findOne(nodeOf(panel, 'review'), 'wfstate').textContent, 'here',
    'the runner moved on to the next stage, and the picture moved with it');

  assert.equal(vm.runInContext(
    'wfActiveKey({ task_id: 2, status: "working", current_stage: "triage" })', context), 'review',
    'a stage key this pipeline does not have is not flagged — a task row outlives the pipeline '
    + 'it was written into, and flagging a node that is not drawn flags nothing');

  assert.equal(vm.runInContext(
    'wfActiveKey({ task_id: 2, status: "failed", current_stage: "lint" })', context), 'lint',
    'a failed task is still answered with the stage it stopped on — that is what its node shows');

  // A task put back in the queue keeps the stage key its last walk left behind until something
  // starts a walk again: `retry`, `retry-failed` and a cancelled run all re-queue one. The server
  // clears the field on those paths (`Task.queued_again`); the canvas does not assume it did.
  assert.equal(vm.runInContext(
    'wfActiveKey({ task_id: 4, status: "pending", current_stage: "lint" })', context), null,
    'a queued task naming a stage its previous walk died on is not standing on it');
  assert.equal(vm.runInContext(
    'wfActiveKey({ task_id: 4, status: "done", current_stage: "lint" })', context), 'done',
    'and a finished one is answered from its status, not from a stage key a stale row left there');
  const queuedPanel = build(graph, { task_id: 4, status: 'pending', current_stage: 'lint' });
  assert.deepEqual(findAll(queuedPanel, 'wfnode').filter((n) => hasClass(n, 'active'))
    .map((n) => n.dataset.stage), [],
    'so a queued task lights no node: the canvas says the run is nowhere, which is where it is');

  // A payload that carries the field seeds the fallback, so a later one that carries only a
  // status (an older task row, a poll that dropped it) still resolves to the same stage.
  vm.runInContext('wfStageMemo.clear()', context);
  vm.runInContext('wfNoteStage({ task_id: 7, status: "working", current_stage: "lint" })',
    context);
  assert.equal(vm.runInContext('wfActiveKey({ task_id: 7, status: "working" })', context), 'lint',
    'the stage a task named is remembered after the field is gone');
  assert.equal(vm.runInContext('wfTrailMemo.has("7")', context), false,
    'but it is not history: a task row names the one stage it is on, and the trail of stages a '
    + 'task walked is drawn from the step rows, which record every one');

  // ... and a task that is not in a walk does not seed it either. `retry` leaves the row with the
  // stage its last attempt died on until the record is cleared; the memo is what the next payload
  // is answered from, so filing that stage would keep drawing the previous attempt.
  vm.runInContext('wfStageMemo.clear()', context);
  vm.runInContext('wfNoteStage({ task_id: 8, status: "pending", current_stage: "lint" })',
    context);
  assert.equal(vm.runInContext('wfStageMemo.has("8")', context), false,
    'a queued task carrying a stage from its last walk files nothing');
  assert.equal(vm.runInContext('wfActiveKey({ task_id: 8, status: "working" })', context), null,
    'so when it starts running there is no old stage to answer with');
  vm.runInContext('wfNoteStage({ task_id: 8, status: "failed", current_stage: "lint" })',
    context);
  assert.equal(vm.runInContext('wfStageMemo.get("8")', context), 'lint',
    'a task that failed on a stage does file it — that is the stage its node shows');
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

// -- per-stage editors: prefilled, and saved one stage at a time -------------
(async () => {
  await liveFlagChecks();
  const panel = build(workflow, awaiting);

  // The review node carries its own text plus Save / Reset to default.
  const review = editorOf(panel, 'review');
  assert.equal(review.ta.value, REVIEW_PROMPT, 'the editor is prefilled with the stage prompt');
  assert.equal(review.ta.readOnly, false, 'awaiting_approval edits are writable');
  assert.equal(review.save.textContent, 'Save');
  assert.equal(review.save.disabled, false);
  assert.equal(review.reset.textContent, 'Reset to default');
  assert.equal(review.reset.disabled, false);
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
  }

  // Save: PUT with only this stage changed (a prompt edit names the stage it
  // edits and carries `prompt`, nothing about which stages run).
  context.calls.length = 0;
  context.apiResult = { ok: true, workflow: (() => {
    const saved = JSON.parse(JSON.stringify(workflow));
    saved.stages[2].prompt = 'CUSTOM review {test_output}';
    return saved;
  })() };
  review.ta.value = 'CUSTOM review {test_output}';
  await review.save.onclick();
  const call = context.calls[context.calls.length - 1];
  assert.equal(call.path, '/api/runs/7/workflow');
  assert.equal(call.opts.method, 'PUT');
  assert.deepEqual(JSON.parse(call.opts.body),
    { stages: [{ stage_key: 'review', prompt: 'CUSTOM review {test_output}' }] },
    'only the edited stage is sent, with its prompt');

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
  }
  assert.equal(findOne(nodeOf(running, 'review'), 'wfcheck').disabled, true,
    'so is the optional stage’s switch: a run being executed has a fixed pipeline');
  // The canvas still tells the story while it cannot be edited.
  assert.ok(hasClass(nodeOf(running, 'test'), 'active'),
    'a running run still flags the stage it is on');
  assert.equal(editorOf(running, 'review').ta.value, REVIEW_PROMPT,
    'the text stays readable when it stops being editable');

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

  // -- reshaping the graph from the canvas ---------------------------------
  // A + on every transition, and a Remove on a stage the run added: both are one
  // PUT carrying one graph operation, and the server decides whether the result
  // is a pipeline it can walk.
  {
    const panel = build(workflow, awaiting);
    const arcs = findAll(panel, 'wfarc');
    const plus = findAll(panel, 'wfadd');
    assert.equal(plus.length, arcs.length, 'every transition carries a + on an editable canvas');
    assert.deepEqual(plus.map((g) => `${g.attrs['data-source']}:${g.attrs['data-outcome']}`),
      arcs.map((a) => `${a.attrs['data-source']}:${a.attrs['data-outcome']}`),
      'each + belongs to the transition it is drawn on');
    for (const g of plus) {
      assert.ok(g.listeners && g.listeners.click, 'the + is clickable');
      assert.ok(hasClass(g, g.attrs['data-outcome']), 'and colours like the edge it sits on');
    }

    vm.runInContext('selectedStatus = "running"', context);
    const locked = build(workflow, awaiting);
    assert.equal(findAll(locked, 'wfadd').length, 0, 'a run past plan review offers no +');
    assert.equal(findAll(locked, 'wfremove').length, 0, 'nor a way to take a stage out');
    assert.equal(findAll(locked, 'wfbefore').length, 0, 'nor a way to insert before a stage');
    assert.equal(findAll(locked, 'wfrename').length, 0, 'nor a way to rename one');
    assert.equal(findAll(locked, 'aimable').length, 0, 'nor a way to move a transition');
    assert.equal(findOne(nodeOf(locked, 'implement'), 'wflabel').textContent, 'Implement',
      'a read-only node shows its name as the text it is');
    assert.ok(findOne(locked, 'wfhint').textContent.includes('read-only'),
      'and says so on the canvas rather than drawing controls that would be refused');
    vm.runInContext('selectedStatus = "awaiting_approval"', context);

    assert.equal(vm.runInContext('wfSlug("Security check")', context), 'security_check',
      'a stage key is the slug of its name');
    assert.equal(vm.runInContext('wfSlug("3rd pass!")', context), 'rd_pass',
      'slugified into the shape Store._checked_stage_key accepts');
    assert.equal(vm.runInContext('wfSlug("")', context), 'new_stage',
      'and never into an empty key');
  }

  // The + on `test —pass→ review` opens the form for that transition.
  const splitPanel = build(workflow, awaiting);
  const onTest = findAll(splitPanel, 'wfadd')
    .find((g) => g.attrs['data-source'] === 'test' && g.attrs['data-outcome'] === 'pass');
  onTest.listeners.click();
  let opened = build(workflow, awaiting);
  let form = findOne(opened, 'wfaddform');
  assert.equal(form.dataset.source, 'test');
  assert.equal(form.dataset.outcome, 'pass');
  assert.equal(findOne(form, 'wfaddhead').textContent, 'insert a stage on test —pass→ review',
    'the form names the transition being split, which is the whole decision');
  assert.equal(findOne(form, 'wfaddkind').children.length, 3,
    'a stage to add is a gate, a step that decides nothing, or a command');
  assert.equal(findOne(form, 'wfaddprompt').value, REVIEW_PROMPT,
    'a new agent stage starts from this run\'s own review instructions — the contract it borrows');
  assert.ok(findOne(form, 'wfaddprompt').value.includes('{test_output}'),
    'so the placeholders the contract demands are there before the user touches anything');
  assert.equal(findOne(form, 'wfaddcommand').style.display, 'none',
    'a gate is not offered a command it would not run');

  const nameField = findOne(form, 'wfaddname');
  assert.equal(nameField.maxLength, 120, 'the name an added stage gets is capped here as it is '
    + 'refused there');
  assert.equal(findOne(form, 'wfaddcommand').maxLength, 2000,
    'and so is the command a stage runs');
  nameField.value = 'Security check';
  nameField.oninput();
  assert.equal(findOne(form, 'wfaddkey').textContent, 'stored as: security_check',
    'the key the stage will be filed under is shown, not invented behind the user\'s back');

  // The graph the server answers an insert with: lint spliced between test and
  // review, with its own edges.
  const withGate = JSON.parse(JSON.stringify(workflow));
  withGate.stages.splice(2, 0, {
    stage_key: 'security_check', label: 'Security check', handler: 'run_agent',
    template_key: 'review', gate: 'verdict', command: null,
    optional: true, is_default: false, enabled: true, position: 2,
    prompt: 'GATE {task_id}: {title}', default_prompt: REVIEW_PROMPT,
  });
  withGate.stages.forEach((s, i) => { s.position = i; });
  withGate.edges = withGate.edges.map((e) =>
    (e.source === 'test' && e.outcome === 'pass' ? { source: 'test', outcome: 'pass', target: 'security_check' } : e))
    .concat([{ source: 'security_check', outcome: 'pass', target: 'review' },
             { source: 'security_check', outcome: 'fail', target: 'fix' }]);

  context.calls.length = 0;
  context.apiResult = { ok: true, workflow: withGate };
  await findOne(form, 'wfinsert').onclick();
  const addCall = context.calls[context.calls.length - 1];
  assert.equal(addCall.path, '/api/runs/7/workflow');
  assert.equal(addCall.opts.method, 'PUT');
  const added = JSON.parse(addCall.opts.body).add_stage;
  assert.deepEqual(added, {
    stage_key: 'security_check', source: 'test', outcome: 'pass', label: 'Security check',
    handler: 'run_agent', prompt: REVIEW_PROMPT,
  }, 'one graph operation: where it goes, what it is, and what it is told');
  assert.ok(added.prompt.includes('{base}') && added.prompt.includes('{test_output}'),
    'the body it stores is the contract its template_key names, placeholders intact');

  const drawn = findById(detail, 'workflow');
  assert.ok(nodeOf(drawn, 'security_check'), 'the canvas redraws with the stage the server added');
  const gateNode = nodeOf(drawn, 'security_check');
  assert.ok(findAll(gateNode, 'wfprompt').length === 1,
    'the new stage carries a prompt editor like any other agent stage');
  assert.equal(findOne(gateNode, 'wfnote').className, 'wfnote saved');
  assert.match(findOne(gateNode, 'wfnote').textContent,
    /added security_check between test and review/,
    'and says what the edit did, on the node it created');
  assert.equal(findAll(gateNode, 'wfremove').length, 1,
    'a stage this run added carries the way to take it back out');
  assert.equal(findAll(nodeOf(drawn, 'review'), 'wfremove').length, 0,
    'the shipped optional stage does not: its enabled switch is its control');
  assert.equal(findAll(drawn, 'wfaddform').length, 0, 'the form closes once the insert lands');
  assert.equal(findAll(drawn, 'wfarc').length, withGate.edges.length,
    'every edge of the reshaped graph is drawn, the new stage\'s two included');
  const gateArcs = findAll(drawn, 'wfarc')
    .filter((a) => a.attrs['data-source'] === 'security_check');
  assert.deepEqual(gateArcs.map((a) => `${a.attrs['data-outcome']}->${a.attrs['data-target']}`),
    ['pass->review', 'fail->fix'],
    'a stage added inside the fix loop gets its own way to fail');

  // A command stage: the form gives it a command and sends no instructions.
  const again = build(withGate, awaiting);
  const onReview = findAll(again, 'wfadd')
    .find((g) => g.attrs['data-source'] === 'review' && g.attrs['data-outcome'] === 'pass');
  onReview.listeners.click();
  opened = build(withGate, awaiting);
  form = findOne(opened, 'wfaddform');
  findOne(form, 'wfaddkind').value = 'command';
  findOne(form, 'wfaddkind').onchange();
  assert.equal(findOne(form, 'wfaddprompt').style.display, 'none',
    'a command stage is not offered instructions it would not send');
  findOne(form, 'wfaddname').value = 'Lint gate';
  findOne(form, 'wfaddname').oninput();
  findOne(form, 'wfaddcommand').value = 'ruff check .';
  const withCommand = JSON.parse(JSON.stringify(withGate));
  withCommand.stages.splice(4, 0, {
    stage_key: 'lint_gate', label: 'Lint gate', handler: 'run_command', template_key: null,
    gate: 'none', command: 'ruff check .', optional: true, is_default: false,
    enabled: true, position: 4, prompt: null, default_prompt: null,
  });
  withCommand.stages.forEach((s, i) => { s.position = i; });
  context.apiResult = { ok: true, workflow: withCommand };
  await findOne(form, 'wfinsert').onclick();
  const cmdCall = JSON.parse(context.calls[context.calls.length - 1].opts.body).add_stage;
  assert.deepEqual(cmdCall, {
    stage_key: 'lint_gate', source: 'review', outcome: 'pass', label: 'Lint gate',
    handler: 'run_command', command: 'ruff check .',
  }, 'a command stage is sent as a handler and a command, with no prompt');
  const commandNode = nodeOf(findById(detail, 'workflow'), 'lint_gate');
  assert.equal(findAll(commandNode, 'wfprompt')[0].disabled, true,
    'its prompt editor is disabled — nothing is sent there');
  // The confirmation of the insert is drawn first; the panel after it explains
  // what the stage does instead, naming the command it runs.
  assert.match(findOne(commandNode, 'wfnote').textContent, /added lint_gate/);
  const settled = build(withCommand, awaiting);
  assert.equal(findOne(nodeOf(settled, 'lint_gate'), 'wfnote').textContent,
    'no prompt: this stage runs ruff check ., and its exit code decides',
    'a command stage says which command it runs');

  // A refusal: the server's reason lands in the form, and the form stays open so
  // the name can be changed — the pipeline on the canvas is the one the run has.
  const refusedPanel = build(withCommand, awaiting);
  findAll(refusedPanel, 'wfadd')
    .find((g) => g.attrs['data-source'] === 'implement' && g.attrs['data-outcome'] === 'pass')
    .listeners.click();
  opened = build(withCommand, awaiting);
  form = findOne(opened, 'wfaddform');
  findOne(form, 'wfaddname').value = 'Lint gate';
  findOne(form, 'wfaddname').oninput();
  findOne(form, 'wfaddkind').value = 'command';
  findOne(form, 'wfaddkind').onchange();
  findOne(form, 'wfaddcommand').value = 'ruff check .';
  context.apiError = new Error(
    "a stage named 'lint_gate' already exists in this workflow");
  await findOne(form, 'wfinsert').onclick();
  assert.equal(findOne(form, 'wferr').textContent,
    "a stage named 'lint_gate' already exists in this workflow",
    'a refused insert says which rule the new graph broke');
  assert.equal(findAll(build(withCommand, awaiting), 'wfaddform').length, 1,
    'and leaves the form open: nothing was stored, so the user is not sent back to the canvas');
  context.apiError = null;

  // Removing it: two clicks, because a stage that goes away takes its instructions
  // with it.
  const removePanel = build(withCommand, awaiting);
  const rm = findOne(nodeOf(removePanel, 'lint_gate'), 'wfremove');
  context.calls.length = 0;
  await rm.onclick();
  assert.equal(rm.textContent, 'Remove it?', 'the first click arms the button');
  assert.equal(context.calls.length, 0, 'and sends nothing');
  context.apiResult = { ok: true, workflow: withGate };
  await rm.onclick();
  const removeCall = context.calls[context.calls.length - 1];
  assert.equal(removeCall.path, '/api/runs/7/workflow');
  assert.deepEqual(JSON.parse(removeCall.opts.body), { remove_stage: 'lint_gate' },
    'the second click PUTs one remove_stage operation');
  const afterRemove = findById(detail, 'workflow');
  assert.equal(findAll(afterRemove, 'wfnode').length, withGate.stages.length,
    'the canvas redraws from the graph the server answered with');
  assert.ok(!findAll(afterRemove, 'wfnode').some((n) => n.dataset.stage === 'lint_gate'),
    'and the stage it removed is not in it');
  assert.equal(findAll(nodeOf(afterRemove, 'security_check'), 'wfremove').length, 1,
    'the stage that stayed added still carries its own way out');
  // The message about a stage that no longer exists has no node to be drawn on, so the panel
  // draws it under the transitions instead of redrawing in silence.
  const removedNote = findOne(afterRemove, 'wfpanelnote');
  assert.equal(removedNote.className, 'wfnote saved wfpanelnote',
    'a removal confirms itself in the panel, not on a node that is gone');
  assert.equal(removedNote.textContent,
    'removed lint_gate: the transitions that led to it now lead on through',
    'and it says what the splice did, in one sentence');
  assert.ok(!removedNote.textContent.includes('"') && !removedNote.textContent.includes('+'),
    'no stray quotes and no concatenation left in the text the user reads');

  // -- moving a transition, inserting in front of a stage, renaming one -------
  // The three graph edits the API offers that are not "add/remove a stage":
  // re-aim one transition (set_edge), splice one in front of a stage (add_stage
  // with `before`), and change a node's name (stages[].label).
  {
    const panel = build(workflow, awaiting);
    const words = findAll(panel, 'aimable');
    const arcs = findAll(panel, 'wfarc');
    assert.equal(words.length, arcs.length,
      'every transition offers its outcome word as the handle for moving it');
    for (const w of words) {
      assert.equal(w.attrs.role, 'button', 'the word is a control, not decoration');
      assert.ok(String(w.attrs['aria-label']).startsWith('move where '),
        'and it says what it moves');
    }

    const belongsTo = (source, outcome) => (w) =>
      w.parent && w.parent.attrs['data-source'] === source
      && w.parent.attrs['data-outcome'] === outcome;
    words.find(belongsTo('test', 'pass')).listeners.click();
    let aimed = build(workflow, awaiting);
    let aimForm = findOne(aimed, 'wfaimform');
    assert.equal(aimForm.dataset.source, 'test');
    assert.equal(aimForm.dataset.outcome, 'pass');
    assert.equal(findOne(aimForm, 'wfaddhead').textContent,
      'move test —pass→ review somewhere else',
      'the form names the transition it is moving, which is the whole decision');
    const pick = findOne(aimForm, 'wfaimtarget');
    assert.equal(pick.value, 'review',
      'it starts on where that transition leads today');
    assert.equal(pick.children.length, workflow.stages.length - 1,
      'the target is one of this run\'s stages, and never the stage the transition leaves');
    assert.ok(!pick.children.some((o) => o.value === 'test'), 'including no way to aim a stage at itself');

    const withLint = JSON.parse(JSON.stringify(workflow));
    withLint.stages.splice(2, 0, {
      stage_key: 'lint_gate', label: 'Lint gate', handler: 'run_command', template_key: null,
      optional: true, is_default: false, enabled: true, position: 2, prompt: '', default_prompt: '',
    });
    withLint.stages.forEach((s, i) => { s.position = i; });
    withLint.edges = workflow.edges.map((e) => ({ ...e }));
    withLint.edges[1] = { source: 'test', outcome: 'pass', target: 'lint_gate' };
    withLint.edges.splice(2, 0, { source: 'lint_gate', outcome: 'pass', target: 'review' },
      { source: 'lint_gate', outcome: 'fail', target: 'fix' });

    context.calls.length = 0;
    context.apiResult = { ok: true, workflow: withLint };
    pick.value = 'lint_gate';
    await findOne(aimForm, 'wfmove').onclick();
    const moveCall = context.calls[context.calls.length - 1];
    assert.equal(moveCall.path, '/api/runs/7/workflow');
    assert.deepEqual(JSON.parse(moveCall.opts.body),
      { set_edge: { source: 'test', outcome: 'pass', target: 'lint_gate' } },
      'moving a transition PUTs one set_edge operation');
    const movedPanel = findById(detail, 'workflow');
    assert.equal(findAll(movedPanel, 'wfaimform').length, 0, 'the form closes once the move lands');
    assert.match(findOne(nodeOf(movedPanel, 'test'), 'wfnote').textContent,
      /moved test —pass→ lint_gate/, 'and says which transition now hands over where');

    const refused = build(workflow, awaiting);
    findAll(refused, 'aimable').find(belongsTo('test', 'fail')).listeners.click();
    const refusedForm = findOne(build(workflow, awaiting), 'wfaimform');
    assert.equal(findOne(refusedForm, 'wfaddhead').textContent,
      'move test —fail→ fix somewhere else');
    context.apiError = new Error("stage 'fix' would be left with no stage leading to it");
    await findOne(refusedForm, 'wfmove').onclick();
    assert.equal(findOne(refusedForm, 'wferr').textContent,
      "stage 'fix' would be left with no stage leading to it",
      'a refused move says which stage the graph would strand');
    assert.equal(findAll(build(workflow, awaiting), 'wfaimform').length, 1,
      'and stays open: nothing was stored, so the run still has the pipeline it had');
    context.apiError = null;

    // In front of a stage, including in front of the first one.
    const frontPanel = build(workflow, awaiting);
    assert.equal(findAll(nodeOf(frontPanel, 'implement'), 'wfbefore').length, 1,
      'the stage a run starts at offers a stage in front of itself');
    assert.equal(findAll(nodeOf(frontPanel, 'review'), 'wfbefore').length, 1,
      'so does a stage in the middle, whose ways in are re-aimed instead');
    assert.equal(findAll(nodeOf(frontPanel, 'done'), 'wfbefore').length, 0,
      'the terminal does not: a stage in front of it belongs on the arrow that reaches it');
    findOne(nodeOf(frontPanel, 'implement'), 'wfbefore').onclick();
    const frontForm = findOne(build(workflow, awaiting), 'wfaddform');
    assert.equal(frontForm.dataset.before, 'implement',
      'the form is opened on the stage, not on a transition');
    assert.equal(frontForm.dataset.source, undefined, 'and carries no transition to split');
    assert.equal(findOne(frontForm, 'wfaddhead').textContent,
      'insert a stage in front of implement', 'its header says which stage it lands on');
    assert.match(findOne(frontForm, 'formhint').textContent,
      /first stage of the pipeline/,
      'and explains that this is how a pipeline gets a new first stage');
    findOne(frontForm, 'wfaddname').value = 'Triage';
    findOne(frontForm, 'wfaddname').oninput();
    const withTriage = JSON.parse(JSON.stringify(workflow));
    withTriage.entry = 'triage';
    withTriage.stages.unshift({
      stage_key: 'triage', label: 'Triage', handler: 'run_agent', template_key: 'review',
      optional: true, is_default: false, enabled: true, position: 0,
      prompt: REVIEW_PROMPT, default_prompt: REVIEW_PROMPT,
    });
    withTriage.stages.forEach((s, i) => { s.position = i; });
    context.calls.length = 0;
    context.apiResult = { ok: true, workflow: withTriage };
    await findOne(frontForm, 'wfinsert').onclick();
    const frontCall = JSON.parse(context.calls[context.calls.length - 1].opts.body).add_stage;
    assert.equal(frontCall.stage_key, 'triage');
    assert.equal(frontCall.before, 'implement', 'the request names the stage to land in front of');
    assert.ok(!('source' in frontCall) && !('outcome' in frontCall),
      'and no transition to split');
    assert.match(findOne(nodeOf(findById(detail, 'workflow'), 'triage'), 'wfnote').textContent,
      /in front of implement, which is now where the run starts/,
      'the confirmation says the run now starts at the stage it added');

    // The name on a node.
    const renamePanel = build(workflow, awaiting);
    const nameBox = findOne(nodeOf(renamePanel, 'review'), 'wfrename');
    assert.equal(nameBox.value, 'Self-review', 'the node\'s name is editable text');
    assert.equal(findOne(nodeOf(renamePanel, 'review'), 'wfkey').textContent, 'review',
      'while its key is still just shown: history is filed under it');
    context.calls.length = 0;
    context.apiResult = { ok: true, workflow };
    nameBox.value = '   ';
    await nameBox.onchange();
    assert.equal(context.calls.length, 0, 'a name of nothing is not sent');
    assert.match(findOne(nodeOf(renamePanel, 'review'), 'wferr').textContent, /named nothing/,
      'and is refused in the words the server refuses it in');
    assert.equal(nameBox.value, 'Self-review', 'with the name put back on the node');
    nameBox.value = 'Security pass';
    await nameBox.onchange();
    assert.deepEqual(JSON.parse(context.calls[context.calls.length - 1].opts.body),
      { stages: [{ stage_key: 'review', label: 'Security pass' }] },
      'renaming a stage PUTs one stage entry carrying the new label');
    const renamed = JSON.parse(JSON.stringify(workflow));
    renamed.stages.find((s) => s.stage_key === 'review').label = 'Security pass';
    const settledBox = findOne(nodeOf(build(renamed, awaiting), 'review'), 'wfrename');
    assert.equal(settledBox.value, 'Security pass',
      'the canvas a save redraws from is the workflow the server answered with');
    context.calls.length = 0;
    await settledBox.onchange();
    assert.equal(context.calls.length, 0,
      'and a name that did not change sends a request to nobody');
  }

  console.log('Workflow canvas checks passed.');
})().catch((error) => { console.error(error); process.exitCode = 1; });
