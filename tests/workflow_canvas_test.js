// The run's workflow as a canvas: a node per stage, a labelled arrow per edge,
// and each stage's instructions editable on the node they belong to — editable
// while the run awaits approval, read-only once it is past plan review.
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

// -- the styling the panel's classes are the hook for ------------------------
for (const [needle, why] of [
  ['.wfnode.active {', 'a hook to flag the stage the run is on'],
  ['.wfnode.failed {', 'a hook for the stage a task failed on'],
  ['.wfnode.off {', 'a hook for a stage the graph skips'],
  ['.wfnode.terminal {', 'a distinct style for the terminal stage'],
  ['textarea.wfprompt', 'the per-stage prompt editor'],
  ['.wfnode .wfbuttons', 'the Save / Reset to default row'],
  ['.wferr {', 'the line a 400/409 is shown on'],
  ['.wfhint {', 'the "stage order and edges are fixed" hint'],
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
assert.ok(/name === "planned"\) \{[\s\S]{0,260}selectRun\(id\)/.test(html),
  'a republished plan (planned) must re-select the run so the new prompts show');
assert.ok(/const wfTask = canvasTask\(data\.tasks\);[\s\S]{0,300}workflowPanel\(selectedWorkflow, wfTask\)/.test(html),
  'renderRun draws the canvas from the fetched workflow and the task the run is on');
assert.ok(/function updateTaskRow[\s\S]{0,520}wfNoteStage\(d\)/.test(html),
  'a patched task row keeps the stage a task failed on flagged');
assert.ok(/function syncTaskRows[\s\S]{0,780}refreshWorkflow\(\)/.test(html),
  'the SSE-lost poll fallback re-flags the canvas as well');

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

function walk(node, visit) {
  visit(node);
  for (const kid of node.children || []) walk(kid, visit);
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
      optional: false, enabled: true, position: 0,
      prompt: 'Build {title} ({task_id}): {description}', default_prompt: 'Build {title} ({task_id}): {description}' },
    { stage_key: 'test', label: 'Tests', handler: 'run_tests', template_key: null,
      optional: false, enabled: true, position: 1, prompt: '', default_prompt: '' },
    { stage_key: 'review', label: 'Self-review', handler: 'run_agent', template_key: 'review',
      optional: true, enabled: true, position: 2, prompt: REVIEW_PROMPT, default_prompt: REVIEW_PROMPT },
    { stage_key: 'fix', label: 'Fix', handler: 'run_agent', template_key: 'fix',
      optional: false, enabled: true, position: 3,
      prompt: 'Repair {title} at {stage} (iteration {iteration}): {error}', default_prompt: 'Repair {title} at {stage} (iteration {iteration}): {error}' },
    { stage_key: 'pr', label: 'PR merge', handler: 'open_pr', template_key: null,
      optional: false, enabled: true, position: 4, prompt: '', default_prompt: '' },
    { stage_key: 'done', label: 'Done', handler: '', template_key: null,
      optional: false, enabled: true, position: 5, prompt: null, default_prompt: null },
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
  const boxes = findAll(node, 'wfenabled');
  return { node, ta: findOne(node, 'wfprompt'), save: findOne(node, 'wfsave'),
           reset: findOne(node, 'wfreset'), err: findOne(node, 'wferr'),
           box: boxes.length === 1 ? boxes[0] : null };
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
  assert.ok(hasClass(nodeOf(panelOff, 'review'), 'off'));
  assert.equal(findOne(nodeOf(panelOff, 'review'), 'wfstate').textContent, 'off');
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

// -- per-stage editors: prefilled, and saved one stage at a time -------------
(async () => {
  const panel = build(workflow, awaiting);

  // The review node carries its own text plus Save / Reset to default.
  const review = editorOf(panel, 'review');
  assert.equal(review.ta.value, REVIEW_PROMPT, 'the editor is prefilled with the stage prompt');
  assert.equal(review.ta.readOnly, false, 'awaiting_approval edits are writable');
  assert.equal(review.save.textContent, 'Save');
  assert.equal(review.save.disabled, false);
  assert.equal(review.reset.textContent, 'Reset to default');
  assert.equal(review.reset.disabled, false);
  // Only an optional stage gets a switch (the server refuses 'enabled' elsewhere).
  assert.equal(review.box.checked, true);
  assert.equal(review.box.disabled, false);
  assert.equal(findAll(nodeOf(panel, 'implement'), 'wfenabled').length, 0);

  // Stages that send no prompt show a disabled editor and say why.
  for (const stage of ['test', 'pr', 'done']) {
    const e = editorOf(panel, stage);
    assert.equal(e.ta.value, '', `${stage} has no prompt to edit`);
    assert.equal(e.ta.disabled, true, `the ${stage} editor is disabled`);
    assert.ok(findOne(e.node, 'wfnote').textContent.includes('no prompt'));
    assert.equal(e.save.disabled, true);
    assert.equal(e.reset.disabled, true);
  }

  // Save: PUT with only this stage changed.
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
    { stages: [{ stage_key: 'review', prompt: 'CUSTOM review {test_output}', enabled: true }] },
    'only the edited stage is sent, with its prompt and its switch');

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
  assert.equal(editorOf(running, 'review').box.disabled, true);
  // The canvas still tells the story while it cannot be edited.
  assert.ok(hasClass(nodeOf(running, 'test'), 'active'),
    'a running run still flags the stage it is on');
  assert.equal(editorOf(running, 'review').ta.value, REVIEW_PROMPT,
    'the text stays readable when it stops being editable');

  // Read-only is the panel's own gate, not a reason to draw less of the graph.
  assert.equal(findAll(running, 'wfnode').length, workflow.stages.length);
  assert.equal(findAll(running, 'wfarc').length, workflow.edges.length);
  assert.equal(findAll(running, 'wfedge').length, workflow.edges.length);

  console.log('Workflow canvas checks passed.');
})().catch((error) => { console.error(error); process.exitCode = 1; });
