const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
async function collect(responses) {
  const plugin = JSON.parse(fs.readFileSync('plugins/gogreenenergy.json'));
  const calls = [];
  const context = vm.createContext({window:{__billcraftGoGreen:{accounts:[{CustomerNo:'10',AccountId:'20'},{CustomerNo:'10',AccountId:'21'}],headers:{Authorization:'Bearer test'},request:{Email:'test@example.invalid'}}},fetch: async (url, opts) => {
    calls.push(JSON.parse(opts.body));
    return {ok:true,json:async()=>responses[calls.length-1]};
  }});
  const step = plugin.getDocuments.find(s=>s.action==='extractAll');
  const result = await vm.runInContext(`(${step.script})()`,context);
  return {result:JSON.parse(JSON.stringify(result)),calls};
}
const row = {InvoiceID:'R1',InvoiceDocumentAdoId:'A1',InvoiceDate:'02.12.2026',InvoiceAmount:'12.34'};
test('go green energy collects all accounts and grouped invoice revisions', async()=>{
  const {result,calls} = await collect([{groupedInvoices:{R1:[row,{...row,InvoiceDocumentAdoId:'A2',InvoiceAmount:'-2.00'}]},invoicesSum:1},{groupedInvoices:{},invoicesSum:0}]);
  assert.equal(result.length,2);
  assert.notEqual(result[0].id,result[1].id);
  assert.equal(result[1].type,'refund');
  assert.equal(calls[1].PSAccountID,'21');
  assert.equal(calls[0].firstLoading,true);
});
test('go green energy rejects errors and missing metadata', async()=>{
  await assert.rejects(collect([{errors:[{ErrorCode:401}]}]), /invoice list/i);
  await assert.rejects(collect([{groupedInvoices:{R1:[{...row,InvoiceDate:null}]},invoicesSum:1}]), /date/i);
});
test('go green energy accepts explicit empty lists', async()=>{
  assert.deepEqual((await collect([{groupedInvoices:{},invoicesSum:0},{groupedInvoices:{},invoicesSum:0}])).result,[]);
});
test('go green energy rejects impossible calendar dates', async()=>{
  for (const date of ['31.02.2026','29.02.2025','2026-99-99']) {
    await assert.rejects(collect([{groupedInvoices:{R1:[{...row,InvoiceDate:date}]},invoicesSum:1},{groupedInvoices:{},invoicesSum:0}]), /date/i);
  }
  assert.equal((await collect([{groupedInvoices:{R1:[{...row,InvoiceDate:'29.02.2024'}]},invoicesSum:1},{groupedInvoices:{},invoicesSum:0}])).result.length,1);
});
