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
