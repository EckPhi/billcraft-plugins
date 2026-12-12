const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const plugin = () => JSON.parse(fs.readFileSync('plugins/energie-ag.json', 'utf8'));
const row = (extra = {}) => ({businessPartnerNumber:'100', contractAccountNumber:'200', invoiceNumber:'R123', invoiceDate:'2026-12-01', total:1234.56, invoiceTypes:['INVOICE'], ...extra});
function capture(response, overrides = {}) {
  const context = vm.createContext({window:{}, URL});
  const step = plugin().getDocuments.find(s => s.action === 'extractNetworkResponse');
  const request = {url:'https://e-portal.energieag.at/service/invoice', method:'POST', status:200, postData:'{}', requestHeaders:{Authorization:'Bearer synthetic'}, body:response, ...overrides};
  const selected = vm.runInContext(`(${step.findResponse})`, context)([request]);
  return {context, selected, request};
}
function list(invoices) {
  const {context} = capture({invoices});
  const step = plugin().getDocuments.find(s => s.action === 'extractAll');
  return JSON.parse(JSON.stringify(vm.runInContext(`(${step.script})()`, context)));
}
test('energie-ag extracts all accounts with gross EUR totals and distinct identities', () => {
  const result = list([row(), row({contractAccountNumber:'201', total:-12.40}), row({invoiceNumber:'ZERO', total:0})]);
  assert.equal(result.length, 3);
  assert.equal(result[0].id, '100:200:R123');
  assert.equal(result[0].date, '2026-12-01');
  assert.equal(result[0].total, '1234.56 EUR');
  assert.equal(result[1].type, 'refund');
  assert.notEqual(result[0].id, result[1].id);
  assert.equal(result[2].total, '0.00 EUR');
  assert.equal(result[0].url, 'https://e-portal.energieag.at/service/invoice/100/200/R123?invoiceType=INVOICE');
});
test('energie-ag handles empty lists, duplicates and extra attachment types', () => {
  assert.deepEqual(list([]), []);
  assert.equal(list([row(),row(),row({invoiceNumber:'DETAIL', invoiceTypes:['SPOT']}),row({invoiceNumber:'BOTH', invoiceTypes:['SPOT','INVOICE']})]).length, 2);
  assert.equal(list([row({invoiceTypes:undefined})]).length, 1);
  assert.throws(() => list([row(),row({total:99})]), /conflicting/i);
});
test('energie-ag rejects unknown envelopes, filtered responses and expired sessions', () => {
  assert.throws(() => capture({error:'expired'}, {status:401}), /HTTP|session/i);
  assert.throws(() => capture({}), /invoice list/i);
  assert.equal(capture({invoices:[]},{postData:'{"from":"2026-01-01"}'}).selected, null);
  assert.equal(capture({invoices:[]},{url:'https://other.invalid/service/invoice'}).selected, null);
  assert.equal(capture({invoices:[]},{url:'https://e-portal.energieag.at/service/invoice/range'}).selected, null);
});
test('energie-ag rejects incomplete metadata, unsafe identifiers and invalid dates', () => {
  for (const invoice of [row({invoiceDate:'2026-02-31'}), row({invoiceDate:'2025-02-29'}), row({invoiceDate:null}), row({total:null}), row({total:''}), row({total:Infinity}), row({total:'1.234,56'}), row({businessPartnerNumber:''}), row({invoiceNumber:'../bad'}), row({invoiceTypes:'INVOICE'})]) {
    assert.throws(() => list([invoice]), /date|amount|identifier|types/i);
  }
  assert.equal(list([row({invoiceDate:'2024-02-29'})]).length, 1);
});
test('energie-ag PDF retrieval preserves authentication and rejects non-PDF responses', async () => {
  const {context} = capture({invoices:[row()]});
  const extraction = plugin().getDocuments.find(s => s.action === 'extractAll');
  vm.runInContext(`(${extraction.script})()`,context);
  const step = extraction.forEach.find(s => s.action === 'extract');
  const script = step.script.replaceAll('{{invoice.index}}', '0');
  context.btoa = s => Buffer.from(s,'binary').toString('base64');
  context.Uint8Array = Uint8Array;
  // Exact ArrayBuffer slice avoids Node's pooled-buffer prefix.
  context.fetch = async (url, opts) => {
    assert.equal(url,'https://e-portal.energieag.at/service/invoice/100/200/R123?invoiceType=INVOICE');
    assert.equal(opts.headers.Authorization,'Bearer synthetic');
    assert.equal(opts.credentials,'same-origin');
    return {ok:true,arrayBuffer:async()=>Uint8Array.from(Buffer.from('%PDF-1.7\nsynthetic')).buffer};
  };
  assert.equal(await vm.runInContext(`(${script})()`,context),Buffer.from('%PDF-1.7\nsynthetic').toString('base64'));
  context.fetch = async()=>({ok:true,arrayBuffer:async()=>Uint8Array.from(Buffer.from('<html>login</html>')).buffer});
  await assert.rejects(vm.runInContext(`(${script})()`,context), /original PDF/i);
  context.fetch = async()=>({ok:false,status:401});
  await assert.rejects(vm.runInContext(`(${script})()`,context), /401/);
});

const {JSDOM} = require('jsdom');
test('energie-ag recognizes the dashboard login redirect and rejects public sign-in', () => {
  const step = plugin().startAuth.find(s => s.action === 'waitForCondition' && s.timeout === 180000);
  assert.ok(step, 'sign-in must recognize both dashboard and invoice landing pages');
  const dom = new JSDOM('<button>Alle Rechnungen anzeigen</button>', {url:'https://e-portal.energieag.at/',runScripts:'outside-only'});
  try {
    const ready = dom.window.eval(`(${step.script})`);
    assert.equal(ready(),true);
    const initial = plugin().startAuth[1];
    assert.equal(initial.action,'waitForCondition','initial navigation may also land on the authenticated dashboard');
    const initialReady = dom.window.eval(`(${initial.script})`);
    assert.equal(initialReady(),true);
    dom.window.document.body.innerHTML='<input id="username"><input id="password">';
    assert.equal(ready(),false);
    dom.window.document.body.innerHTML='<article class="app-invoices"><input id="global-filter"></article>';
    assert.equal(ready(),true);
  } finally { dom.window.close(); }
});
