// Exercise the actual form functions with delayed provider responses.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const html = fs.readFileSync('slop_churner/ui.html', 'utf8');
const source = html.slice(html.indexOf('// Model options always'), html.indexOf('// PR/MR availability:'));
function element(value = '') {
  const el = { value, disabled: false, children: [], textContent: '',
    replaceChildren() { this.children = []; this.value = ''; },
    appendChild(child) { this.children.push(child); if (this.children.length === 1) this.value = child.value; },
  };
  return el;
}
const fields = Object.fromEntries(['f-model', 'f-start', 'f-provider-url', 'f-provider-key', 'f-agent', 'f-model-hint'].map(id => [id, element()]));
fields['f-provider-url'].value = 'http://first/v1';
fields['f-agent'].value = 'pi';
const requests = [];
const timers = new Map();
let nextTimer = 0;
const context = vm.createContext({
  $: id => fields[id],
  document: { createElement: () => element() },
  api: (_path, opts) => new Promise((resolve, reject) => requests.push({resolve, reject, body: JSON.parse(opts.body)})),
  setTimeout: fn => { timers.set(++nextTimer, fn); return nextTimer; },
  clearTimeout: id => timers.delete(id),
});
vm.runInContext(source, context);
const call = code => vm.runInContext(code, context);
(async () => {
  call('setModelField([])');
  assert.equal(fields['f-start'].disabled, true);
  assert.equal(fields['f-model'].disabled, true);
  const first = call('loadModels()');
  fields['f-provider-url'].value = 'http://second/v1';
  call('providerChanged()');
  assert.equal(fields['f-start'].disabled, true, 'switch must immediately block runs');
  const second = call('loadModels()');
  requests[1].resolve({models: ['second-model']});
  await second;
  assert.equal(fields['f-model'].value, 'second-model');
  assert.equal(fields['f-start'].disabled, false);
  requests[0].resolve({models: ['stale-first-model']});
  await first;
  assert.equal(fields['f-model'].value, 'second-model', 'late old response must be ignored');
  const empty = call('loadModels()');
  requests[2].resolve({models: []});
  await empty;
  assert.equal(fields['f-start'].disabled, true);
  assert.equal(fields['f-model'].value, '');
  const failed = call('loadModels()');
  requests[3].reject(new Error('Provider authentication failed'));
  await failed;
  assert.equal(fields['f-start'].disabled, true);
  assert.equal(fields['f-model-hint'].textContent, 'Provider authentication failed');
  call('setModelField(["one", "two"])');
  fields['f-model'].value = 'two';
  call('setModelField(["one", "two"])');
  assert.equal(fields['f-model'].value, 'two', 'refresh preserves an available selection');
  call('submittingRun = true; setModelField(["one"])');
  assert.equal(fields['f-start'].disabled, true, 'polling cannot reenable a submitting form');
  console.log('Provider form behavior checks passed.');
})().catch(error => { console.error(error); process.exitCode = 1; });
