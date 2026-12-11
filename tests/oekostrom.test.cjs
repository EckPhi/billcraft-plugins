const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const plugin = () => JSON.parse(fs.readFileSync('plugins/oekostrom.json', 'utf8'));
function browser(invoices) {
  const calls = [];
  const context = {
    URL, URLSearchParams,
    window: {proxy_url: 'https://mein.oekostrom.at/wp-content/plugins/oekostrom-kundenportal/includes/proxy.php', api: 'sdk'},
    document: {cookie: 'oekp_l=test-session'},
    sessionStorage: {getItem: () => JSON.stringify({user_data: {_cusIDs: ['10'], _accIDs: ['20', '21'], PortalName:'OEKOSTROM'}})},
    fetch: async (url, opts) => {
      calls.push({url, body: JSON.parse(opts.body)});
      return {ok: true, json: async () => url.includes('endpoint=GetInvoices') ? invoices : {DataBase64:'JVBERi0xLjQ=', MimeType:'application/pdf'}};
    }
  };
  return {context: vm.createContext(context), calls};
}
async function list(invoices) {
  const b = browser(invoices);
  const step = plugin().getDocuments.find(s => s.action === 'extractAll');
  const result = await vm.runInContext(`(${step.script})()`, b.context);
  return {...b, result: JSON.parse(JSON.stringify(result)), step};
}
test('oekostrom collects all account PDFs with actual date and gross amount', async () => {
  const {result, calls} = await list([
    {AccId:'20', InvId:'99', InvoiceNumber:'R99', PostDate:'02.12.2026', InvAmount:'48.90', AdoId:'A1'},
    {AccId:'21', InvId:'99', InvoiceNumber:'R99', PostDate:'03.12.2026', InvAmount:'-12.40', AdoId:'A2'}
  ]);
  assert.equal(result.length, 2);
  assert.notEqual(result[0].id, result[1].id);
  assert.equal(result[0].date, '02.12.2026');
  assert.equal(result[0].total, '48.90 EUR');
  assert.equal(result[1].type, 'refund');
  assert.equal(calls[0].body.AccIDs, '20,21');
});
test('oekostrom skips non-downloadable installments and repeated archive IDs', async () => {
  const invoice = {AccId:'20', InvId:'99', PostDate:'02.12.2026', InvAmount:'48.90', AdoId:'A1'};
  const {result} = await list([invoice, {...invoice}, {AccId:'20', InvId:'100', PostDate:'02.12.2026', InvAmount:'10'}]);
  assert.equal(result.length, 1);
});
test('oekostrom accepts an explicit empty invoice list', async () => {
  assert.deepEqual((await list([])).result, []);
});
test('oekostrom rejects expired sessions and malformed downloadable invoices', async () => {
  await assert.rejects(list({Status:'SESSIONTIMEOUT'}), /invoice list|session/i);
  await assert.rejects(list([{AccId:'20', InvId:'99', AdoId:'A1', InvAmount:'48.90'}]), /date/i);
});
test('oekostrom rejects impossible calendar dates', async () => {
  for (const date of ['31.02.2026','29.02.2025','2026-99-99']) {
    await assert.rejects(list([{AccId:'20',InvId:'99',AdoId:'A1',InvAmount:'48.90',PostDate:date}]), /date/i);
  }
  assert.equal((await list([{AccId:'20',InvId:'99',AdoId:'A1',InvAmount:'48.90',PostDate:'29.02.2024'}])).result.length,1);
});

const {JSDOM} = require('jsdom');
for (const flow of ['checkAuth', 'startAuth', 'getDocuments']) {
  test(`oekostrom closes delayed cookie banner before ${flow}`, async () => {
    const dom = new JSDOM('<div id="usercentrics-root"></div>', {runScripts: 'outside-only'});
    try {
      const {window} = dom;
      const root = window.document.getElementById('usercentrics-root').attachShadow({mode: 'open'});
      const steps = plugin()[flow].filter(step => step.action !== 'navigate');
      const step = steps[0];
      assert.equal(step.action, 'waitForCondition', 'dismiss cookies before auth or extraction');
      const poll = window.eval(`(${step.script})`);
      assert.equal(await poll(), false, 'wait for delayed consent manager');
      let required = true;
      window.UC_UI = {isInitialized: () => true, isConsentRequired: () => required};
      root.innerHTML = '<button data-testid="uc-deny-all-button" disabled>Nur notwendige Cookies</button><button data-testid="uc-accept-all-button">Alle akzeptieren</button>';
      const dismiss = root.querySelector('[data-testid="uc-deny-all-button"]');
      dismiss.onclick = () => { required = false; root.innerHTML = ''; };
      root.querySelector('[data-testid="uc-accept-all-button"]').onclick = () => assert.fail('Must not accept optional cookies');
      assert.equal(await poll(), false, 'disabled banner remains blocking');
      assert.equal(required, true);
      dismiss.disabled = false;
      assert.equal(await poll(), false, 'wait for dismissal after click');
      assert.equal(root.children.length, 0, 'banner was closed');
      assert.equal(required, false, 'necessary cookie choice was saved');
      assert.equal(await poll(), true);
      assert.equal(await poll(), true, 'saved consent needs no new click');
    } finally {
      dom.window.close();
    }
  });
}

// Rendered portal controls use generated IDs and stable login_form_* names,
// and a login_submit button disabled until reactive validation completes.
async function signIn({prefilled = false, credentials = {username: 'test-user', password: 'test-password'}} = {}) {
  const dom = new JSDOM('<form id="newsletter"><button type="submit">Newsletter abonnieren</button></form><form class="login_form"><input id="input_id-generated-user" name="login_form_username_login"><input id="input_id-generated-password" name="login_form_password_login" type="password"><button class="login_submit" type="submit" disabled>Anmelden</button></form>', {url: 'https://mein.oekostrom.at/', runScripts: 'outside-only'});
  const {window} = dom;
  const events = [];
  let consent = true;
  window.UC_UI = {isInitialized: () => true, isConsentRequired: () => consent};
  const root = window.document.createElement('div');
  root.id = 'usercentrics-root';
  window.document.body.append(root);
  root.attachShadow({mode: 'open'}).innerHTML = '<button data-testid="uc-deny-all-button">Nur notwendige Cookies</button>';
  root.shadowRoot.querySelector('button').onclick = () => {consent = false; root.shadowRoot.innerHTML = ''; events.push('cookies');};
  const username = window.document.querySelector('[name="login_form_username_login"]');
  const password = window.document.querySelector('[name="login_form_password_login"]');
  const button = window.document.querySelector('.login_submit');
  if (prefilled) {username.value = credentials.username; password.value = credentials.password;}
  window.document.querySelector('#newsletter').onsubmit = event => {event.preventDefault(); assert.fail('Must not submit newsletter');};
  window.document.querySelector('.login_form').onsubmit = event => {
    event.preventDefault();
    assert.equal(consent, false);
    assert.equal(username.value, credentials.username);
    assert.equal(password.value, credentials.password);
    events.push('Anmelden');
    window.document.cookie = 'oekp_l=test-session';
    window.sessionStorage.setItem('sharedData', JSON.stringify({user_data: {_accIDs: ['20']}}));
  };
  const render = value => value.replace(/\{\{credentials\.(\w+)\}\}/g, (_, key) => credentials[key] || '');
  const evaluate = script => window.eval(`(${render(script)})()`);
  async function steps(list) {
    for (const step of list) {
      if (step.action === 'navigate') continue;
      if (step.action === 'type') {
        assert.equal(consent, false, 'wait for cookie dismissal before typing');
        const field = window.document.querySelector(step.selector);
        assert.ok(field, `Missing field ${step.selector}`);
        field.value = render(step.value);
        field.dispatchEvent(new window.Event('input', {bubbles: true}));
      } else if (step.action === 'if') {
        await steps(evaluate(step.script) ? step.then : step.else || []);
      } else if (step.action === 'click') {
        const target = window.document.querySelector(step.selector);
        assert.ok(target, 'login button must exist');
        // BillCraft click waits for actionability; Svelte validation completes later.
        assert.equal(button.disabled, true);
        await Promise.resolve();
        button.disabled = !(username.value && password.value);
        assert.equal(target.disabled, false);
        target.click();
      } else if (step.action === 'waitForCondition') {
        let ready = false;
        for (let i = 0; i < 3; i++) {
          if (step.timeout === 120000 && !credentials.username && !credentials.password) {
            events.push('manual sign-in');
            window.document.cookie = 'oekp_l=manual-session';
            window.sessionStorage.setItem('sharedData', JSON.stringify({user_data: {_accIDs: ['20']}}));
          }
          if (await evaluate(step.script)) {ready = true; break;}
        }
        assert.equal(ready, true, 'sign-in must reach an authenticated session');
      } else assert.fail(`Unhandled action ${step.action}`);
    }
  }
  try {await steps(plugin().startAuth); return events;} finally {window.close();}
}
for (const prefilled of [false, true]) {
  test(`oekostrom submits Anmelden after validation (prefilled=${prefilled})`, async () => {
    assert.deepEqual(await signIn({prefilled}), ['cookies', 'Anmelden']);
  });
}

test('oekostrom leaves submission to the user without saved credentials', async () => {
  assert.deepEqual(await signIn({credentials: {username: '', password: ''}}), ['cookies', 'manual sign-in']);
});

test('oekostrom identifies archived documents with a null invoice ID', async () => {
  const row = {AccId: 20, InvId: null, CinId: 7, AdoId: 100, PostDate: '02.12.2026', InvAmount: '-12.40'};
  const {result} = await list([row, {...row}, {...row, AdoId: 101}, {...row, AccId: 21}]);
  assert.equal(result.length, 3);
  assert.equal(new Set(result.map(invoice => invoice.id)).size, 3);
  assert.equal(result[0].type, 'refund');
  assert.equal((await list([row])).result[0].id, result[0].id);
  assert.equal((await list([{...row, InvId: 99}])).result[0].id, '20:99');
});

test('oekostrom sends numeric archive IDs as strings like the portal client', async () => {
  const {context, calls, step} = await list([{AccId:20, InvId:null, AdoId:100, PostDate:'02.12.2026', InvAmount:'48.90'}]);
  const download = step.forEach.find(step => step.action === 'extract');
  const pdf = await vm.runInContext(`(${download.script.replace('{{invoice.index}}', '0')})()`, context);
  assert.equal(pdf, 'JVBERi0xLjQ=');
  assert.equal(calls[1].body.AdoId, '100');
});
