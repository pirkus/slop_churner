// Repository-specific forge detection and Tangled setup hints in the web form.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const html = fs.readFileSync('slop_churner/ui.html', 'utf8');
const source = html.slice(html.indexOf('// PR/MR availability:'), html.indexOf('// ---- isolation select'));
const fields = {
  'f-repo': { value: '/home/filken/dev/budget' },
  'f-pr': { checked: true, disabled: false },
  'f-pr-hint': { textContent: '', className: '' },
};
let response;
let request;
const context = vm.createContext({
  $: id => fields[id],
  api: async path => { request = path; return response; },
});
vm.runInContext(source, context);
const load = () => vm.runInContext('loadForgeStatus()', context);

(async () => {
  response = { forges: [{ name: 'tgl', available: true, authenticated: false, detail: 'no login' }] };
  await load();
  assert.equal(request, '/api/forge?repo=%2Fhome%2Ffilken%2Fdev%2Fbudget');
  assert.equal(fields['f-pr'].disabled, false);
  assert.match(fields['f-pr-hint'].textContent, /tgl auth login/);
  assert.match(fields['f-pr-hint'].textContent, /TGL_ACCOUNT and TGL_APP_PASSWORD/);

  response.forges[0].authenticated = true;
  await load();
  assert.equal(fields['f-pr-hint'].textContent, '');

  response.forges[0].available = false;
  await load();
  assert.equal(fields['f-pr'].disabled, true);
  assert.equal(fields['f-pr'].checked, false);
  assert.match(fields['f-pr-hint'].textContent, /tgl is required.*not on PATH/);

  response = { forges: [{ name: '', available: false, authenticated: false, detail: 'no remote configured' }] };
  await load();
  assert.equal(fields['f-pr-hint'].textContent, 'no remote configured');
  console.log('Forge form behavior checks passed.');
})().catch(error => { console.error(error); process.exitCode = 1; });
