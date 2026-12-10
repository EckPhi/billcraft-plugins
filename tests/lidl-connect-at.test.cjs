const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
async function collect(user, payments=[], vouchers=[]) {
  const plugin=JSON.parse(fs.readFileSync('plugins/lidl-connect-at.json'));
  const calls=[];
  const ctx=vm.createContext({URL,URLSearchParams,window:{user:{user:{id:5,accounts:[{id:10,endpoints:[{id:20}]}]}}},document:{querySelector:()=>({content:'test-csrf'})},fetch:async(url,opts)=>{
    calls.push({url,body:JSON.parse(opts.body)});
    return {ok:true,json:async()=>url.endsWith('login-check')?user:url.endsWith('invoice-list')?payments:vouchers};
  }});
  const step=plugin.getDocuments.find(s=>s.action==='extractAll');
  return {result:JSON.parse(JSON.stringify(await vm.runInContext(`(${step.script})()`,ctx))),calls};
}
const user={accounts:[{id:10,currency:'EUR',endpoints:[{id:20}]}]};
test('Lidl Connect uses account ID for invoices and endpoint ID for vouchers',async()=>{
  const {result,calls}=await collect(user,[{id:42,postingDate:'2026-12-02T10:00:00+01:00',amount:20}],[{id:43,consumedDate:'2026-12-03T10:00:00+01:00',balanceAdvice:10}]);
  assert.equal(result.length,2);
  assert.equal(result[0].date,'2026-12-02');
  assert.equal(result[0].total,'20 EUR');
  assert.equal(new URL(result[0].url).searchParams.get('accountId'),'10');
  assert.equal(new URL(result[1].url).searchParams.get('endpointId'),'20');
  assert.equal(result[1].type,'receipt');
  assert.deepEqual(calls[1].body,{userId:5,endpointId:20,accountId:10});
  assert.deepEqual(calls[2].body,{userId:5,endpointId:20});
});
test('Lidl Connect collects accounts once and removes duplicate records',async()=>{
  const {result}=await collect(user,[{id:42,postingDate:'2026-12-02',amount:20},{id:42,postingDate:'2026-12-02',amount:20}],[]);
  assert.equal(result.length,1);
});
test('Lidl Connect accepts explicit empty lists',async()=>{
  assert.deepEqual((await collect(user)).result,[]);
});
test('Lidl Connect rejects expired sessions and malformed invoice lists',async()=>{
  await assert.rejects(collect({error:'not authenticated'}),/session|account/i);
  await assert.rejects(collect(user,{}),/invoice list/i);
  await assert.rejects(collect(user,[{id:42,amount:20}]),/date/i);
});
test('Lidl Connect rejects impossible calendar dates',async()=>{
  for (const date of ['2026-02-31','2025-02-29','2026-99-99']) {
    await assert.rejects(collect(user,[{id:42,postingDate:date,amount:20}]), /date/i);
  }
  assert.equal((await collect(user,[{id:42,postingDate:'2024-02-29',amount:20}])).result.length,1);
});
