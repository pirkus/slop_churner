// Exercise the isolation select and its /api/isolation status loader.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const html = fs.readFileSync('slop_churner/ui.html', 'utf8');
const source = html.slice(html.indexOf('// ---- isolation select'), html.indexOf('// ---- boot'));
assert.ok(source.includes('async function loadIsolationStatus'),
  'ui.html must define loadIsolationStatus() in the isolation section');

// -- the select itself is static markup: exactly two options, `none` default --
const block = html.slice(html.indexOf('<summary>parameters</summary>'), html.indexOf('</details>'));
assert.ok(block.includes('<select id="f-isolation"'),
  'the isolation select must live inside the collapsed parameters block');
const select = /<select id="f-isolation">([\s\S]*?)<\/select>/.exec(html);
assert.ok(select, 'ui.html has no <select id="f-isolation">');
const options = [...select[1].matchAll(/<option value="([^"]*)"([^>]*)>([^<]*)<\/option>/g)]
  .map((m) => ({ value: m[1], text: m[3].trim(), selected: m[2].includes('selected') }));
assert.deepEqual(options.map((o) => o.value), ['none', 'firecracker'],
  'isolation must offer exactly the two CLI modes');
assert.equal(options.filter((o) => o.selected).map((o) => o.value).join('|'), 'none',
  'isolation must default to none');

// -- minimal fake DOM --------------------------------------------------------
function element(value = '', className = '') {
  return {
    value, disabled: false, checked: true, className, textContent: '', options: [],
    replaceChildren() { this.options = []; },
    appendChild(child) { this.options.push(child); },
  };
}
const fields = Object.fromEntries([
  'f-isolation', 'f-isolation-hint', 'f-provider-url', 'f-provider-key', 'f-prompt',
  'f-repo', 'f-base', 'f-agent', 'f-model', 'f-test', 'f-iter', 'f-tasks', 'f-budget',
  'f-pr', 'f-atimeout', 'f-ttimeout',
].map(id => [id, element('', id === 'f-isolation-hint' ? 'formhint' : '')]));
// The select starts out exactly as the browser builds it from the markup.
fields['f-isolation'].options = options.map(o => ({ value: o.value, textContent: o.text }));
fields['f-isolation'].value = options.find(o => o.selected).value;
fields['f-provider-url'].value = 'http://first/v1';
fields['f-model'].value = 'some-model';

let payload = null;         // what /api/isolation answers for the next call
let failApi = false;        // endpoint failure must not break the form
const context = vm.createContext({
  $: id => fields[id],
  document: { createElement: () => element() },
  api: () => failApi ? Promise.reject(new Error('HTTP 404'))
                     : Promise.resolve(payload),
  val: (id, num) => {
    const v = String(fields[id].value ?? '').trim();
    if (v === '') return null;
    return num ? Number(v) : v;
  },
});
vm.runInContext(source, context);
const call = code => vm.runInContext(code, context);
const isolation = fields['f-isolation'];
const hint = fields['f-isolation-hint'];

(async () => {
  // (c) firecracker unusable on the server: warn, and snap back to `none`.
  isolation.value = 'firecracker';
  payload = { modes: ['none', 'firecracker'], firecracker: { available: false, binary: null } };
  await call('loadIsolationStatus()');
  assert.equal(hint.className, 'formhint formwarn', 'an unusable firecracker needs the warning hint');
  assert.match(hint.textContent, /firecracker is not available/i);
  assert.match(hint.textContent, /kernel\/rootfs/, 'the hint must say why it is unavailable');
  assert.equal(isolation.value, 'none', 'a host without firecracker cannot keep the microVM choice');

  // A dead endpoint is the same story: warn, never throw, never disable the form.
  failApi = true;
  isolation.value = 'firecracker';
  await call('loadIsolationStatus()');
  assert.equal(hint.className, 'formhint formwarn');
  assert.equal(isolation.value, 'none');
  failApi = false;

  // (a) both options always stay selectable, and a usable host keeps the choice.
  isolation.value = 'firecracker';
  payload = { modes: ['none', 'firecracker'], firecracker: { available: true, binary: '/usr/bin/firecracker' } };
  await call('loadIsolationStatus()');
  assert.equal(isolation.disabled, false);
  assert.equal(isolation.options.length, 2);
  assert.deepEqual(isolation.options.map(o => o.value), ['none', 'firecracker']);
  assert.equal(isolation.value, 'firecracker', 'a host with firecracker keeps the chosen mode');
  assert.equal(hint.className, 'formhint', 'no warning when firecracker is available');
  assert.doesNotMatch(hint.textContent, /not available/i);

  // (d) the run payload carries the chosen mode through to POST /api/runs.
  const bodyStart = html.indexOf('const body = {');
  assert.ok(bodyStart > 0, 'ui.html has no run payload builder');
  // (the payload builder is evaluated as its own function so `const body`
  // does not collide with the previous evaluation in the shared context)
  const bodySource = html.slice(bodyStart, html.indexOf('};', bodyStart) + 2);
  const buildBody = () => vm.runInContext(`(() => { ${bodySource} return body; })()`, context);
  assert.ok(bodySource.includes('isolation: $("f-isolation").value'),
    'the run payload must send the isolation select');
  isolation.value = 'firecracker';
  const body = buildBody();
  assert.equal(body.isolation, 'firecracker');
  assert.equal(body.model, 'some-model', 'the rest of the payload still builds');
  isolation.value = 'none';
  assert.equal(buildBody().isolation, 'none');

  // (e) every run shows its mode in the detail meta chips.
  assert.ok(html.includes('["isolation", P.isolation || "none"]'),
    'the run meta row must show the isolation mode');

  console.log('Isolation form behavior checks passed.');
})().catch(error => { console.error(error); process.exitCode = 1; });
