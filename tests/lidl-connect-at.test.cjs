const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const {JSDOM} = require('jsdom');

// Execute the definition's sign-in steps against the public client's form shape.
// No provider requests or real credentials are used.
async function signIn({method, consent='banner', credentials={username:'06601234567',password:'00123456'}}={}) {
  const plugin=JSON.parse(fs.readFileSync('plugins/lidl-connect-at.json'));
  const dom=new JSDOM('<form><input id="identifier"><input id="password" type="password"><button type="submit">LOGIN</button></form>',{url:'https://selfcare.lidl-connect.at',runScripts:'outside-only'});
  const {window}=dom;
  const events=[];
  let closed=consent==='saved', tick=0;
  const showBanner=()=>{
    window.document.body.insertAdjacentHTML('beforeend','<div id="onetrust-banner-sdk"><button id="onetrust-reject-all-handler">Reject</button><button id="onetrust-accept-btn-handler">Accept all</button></div>');
    window.document.querySelector('#onetrust-reject-all-handler').onclick=()=>{
      events.push('reject cookies');
      window.document.querySelector('#onetrust-banner-sdk').style.display='none';
      closed=true;
    };
    window.document.querySelector('#onetrust-accept-btn-handler').onclick=()=>{throw new Error('Must not accept all cookies');};
  };
  if(consent!=='delayed' && consent!=='unavailable') window.OneTrust={IsAlertBoxClosed:()=>closed};
  if(consent==='banner' || consent==='stuck') showBanner();
  if(consent==='stuck') window.document.querySelector('#onetrust-reject-all-handler').onclick=()=>{};
  const render=value=>value.replace(/\{\{([^}]+)\}\}/g,(_,path)=>{
    const ctx={config:{loginMethod:method ?? plugin.configSchema.loginMethod?.default},credentials};
    return path.split('.').reduce((value,key)=>value?.[key],ctx) ?? '';
  });
  const evaluate=script=>window.eval(`(${render(script)})()`);
  window.document.querySelector('form').addEventListener('submit',event=>{
    event.preventDefault();
    events.push('submit');
    window.document.body.insertAdjacentHTML('beforeend','<a href="/customer/logout">Logout</a>');
  });
  async function steps(list) {
    for(const step of list) {
      if(step.action==='navigate') {window.location.hash=new URL(render(step.url)).hash;events.push(window.location.hash);}
      else if(step.action==='if') await steps(evaluate(step.script)?step.then:step.else || []);
      else if(step.action==='waitForCondition') {
        let ready=false;
        for(let attempt=0;attempt<6;attempt++) {
          if(consent==='delayed' && ++tick===3) {window.OneTrust={IsAlertBoxClosed:()=>closed};showBanner();}
          if(await evaluate(step.script)) {ready=true;break;}
        }
        if(!ready) throw new Error('Cookie handling timed out');
      }
      else if(step.action==='type') {
        assert.equal(closed,true,'credentials must wait for cookie dismissal');
        const field=window.document.querySelector(step.selector);
        assert.ok(field,`Missing field ${step.selector}`);
        field.value=render(step.value);
        field.dispatchEvent(new window.Event('input',{bubbles:true}));
        events.push(`fill ${field.id}`);
      }
      else if(step.action==='click') window.document.querySelector(step.selector).click();
      else if(step.action==='waitForElement') {
        if(!credentials.username && !credentials.password) {
          events.push('manual sign-in');
          window.document.body.insertAdjacentHTML('beforeend','<a href="/customer/logout">Logout</a>');
        }
        assert.ok(window.document.querySelector(step.selector),'sign-in must wait for the authenticated marker');
      }
      else throw new Error(`Unsupported sign-in action: ${step.action}`);
    }
  }
  try {
    assert.equal(plugin.autofill,false,'background autofill must not race cookie handling');
    await steps(plugin.startAuth);
    return {events,username:window.document.querySelector('#identifier').value,password:window.document.querySelector('#password').value};
  } finally {window.close();}
}
test('Lidl Connect fills and submits PUK or password only after dismissing cookies',async()=>{
  for(const [method,route,password] of [['puk','#/puk','00123456'],['password','#/','test-Password!']]) {
    const result=await signIn({method,credentials:{username:'06601234567',password}});
    assert.deepEqual(result.events,[route,'reject cookies','fill identifier','fill password','submit']);
    assert.equal(result.username,'06601234567');
    assert.equal(result.password,password);
  }
});
test('Lidl Connect retains PUK as the default and handles saved cookie consent',async()=>{
  assert.deepEqual((await signIn({consent:'saved'})).events,['#/puk','fill identifier','fill password','submit']);
});
test('Lidl Connect waits for a delayed cookie banner before entering credentials',async()=>{
  assert.deepEqual((await signIn({method:'password',consent:'delayed'})).events,['#/','reject cookies','fill identifier','fill password','submit']);
});
test('Lidl Connect does not enter credentials when cookie handling cannot complete',async()=>{
  for(const consent of ['unavailable','stuck']) await assert.rejects(signIn({consent}),/Cookie handling timed out/);
});
test('Lidl Connect leaves submission to the user when credentials are not saved',async()=>{
  const {events}=await signIn({credentials:{username:'',password:''}});
  assert.deepEqual(events,['#/puk','reject cookies','fill identifier','fill password','manual sign-in']);
});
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
