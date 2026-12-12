// Review verdicts on the web UI's step cards.
// A rejected review must read as rejected (and as failed), not as a plain
// "review" card identical to an approved one.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const html = fs.readFileSync('slop_churner/ui.html', 'utf8');

// -- the card renderer itself (stageLabel + stepCard) -------------------------
const source = html.slice(
  html.indexOf('// The review stage carries an explicit verdict'),
  html.indexOf('// ---- live updates'));
assert.ok(source.includes('function stageLabel') && source.includes('function stepCard'),
  'ui.html must render step cards through stageLabel()/stepCard()');

// The rejection is styled like a failed stage: red chip, next to the red fail badge.
assert.ok(/\.steptop \.stage\.reject \{[^}]*var\(--red\)/.test(html),
  'ui.html must style a rejected review chip as a failure');

// -- minimal fake DOM ---------------------------------------------------------
function element() {
  const classList = {
    _set: new Set(),
    add(...names) { names.forEach((n) => this._set.add(n)); },
    contains(name) { return this._set.has(name); },
  };
  return {
    className: '', dataset: {}, textContent: '', children: [], classList,
    append(...kids) { this.children.push(...kids); },
    appendChild(kid) { this.children.push(kid); return kid; },
  };
}
const context = vm.createContext({
  document: { createElement: () => element() },
  esc: (el, text) => { el.textContent = text ?? ''; },   // same as ui.html's esc()
  fmtDur: (x) => (x == null ? '' : x.toFixed(1) + 's'),
});
vm.runInContext(source, context);
const card = (step) => vm.runInContext(`stepCard(${JSON.stringify(step)})`, context);

function find(node, cls) {
  if (String(node.className).split(/\s+/).includes(cls)) return node;
  for (const child of node.children || []) {
    const hit = find(child, cls);
    if (hit) return hit;
  }
  return null;
}

// -- rejected review: verdict on the chip, and the failure look ---------------
const rejected = card({ iteration: 1, stage: 'review', ok: 0, verdict: 'reject',
                        output: 'REJECT: missing tests', duration: 1.5 });
const rejectedChip = find(rejected, 'stage');
assert.equal(rejectedChip.textContent, 'review · rejected');
assert.ok(rejectedChip.classList.contains('reject'),
  'a rejected review chip must carry the failure styling hook');
assert.equal(find(rejected, 'ok').className, 'ok fail');
assert.equal(find(rejected, 'ok').textContent, '✗ fail');
assert.equal(find(rejected, 'iter').textContent, 'iter 1');
assert.equal(rejected.dataset.key, '1:review',
  'the card key stays <iteration>:<stage> so live and persisted cards dedupe');
assert.equal(find(rejected, 'log').textContent, 'REJECT: missing tests');

// -- approved review: same stage, different word, still a pass ---------------
const approved = card({ iteration: 2, stage: 'review', ok: 1, verdict: 'approve',
                        output: 'APPROVE', duration: 0.5 });
assert.equal(find(approved, 'stage').textContent, 'review · approved');
assert.ok(!find(approved, 'stage').classList.contains('reject'));
assert.equal(find(approved, 'ok').className, 'ok pass');

// -- skipped review (reviewer unavailable): advisory, not a failure ----------
const skipped = card({ iteration: 1, stage: 'review', ok: 1, verdict: 'skipped',
                       output: '$ agent rc=127', duration: 0.1 });
assert.equal(find(skipped, 'stage').textContent, 'review · skipped');
assert.equal(find(skipped, 'ok').className, 'ok pass');

// -- every other stage keeps its plain label and no verdict ------------------
for (const stage of ['implement', 'fix', 'test', 'pr']) {
  const plain = card({ iteration: 1, stage, ok: 1, output: 'x', duration: 0.2 });
  const chip = find(plain, 'stage');
  assert.equal(chip.textContent, stage, `${stage} must keep its bare label`);
  assert.ok(!chip.classList.contains('reject'));
}
// A pre-migration review row (no recorded verdict) still renders as before.
const legacy = card({ iteration: 1, stage: 'review', ok: 1, output: 'APPROVE', duration: 0.2 });
assert.equal(find(legacy, 'stage').textContent, 'review');

console.log('Review verdict step-card checks passed.');
