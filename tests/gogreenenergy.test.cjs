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
for (const realmHeader of ['Portal-Realm', 'portal-realm']) {
  test(`go green energy preserves ${realmHeader} for invoice lists and PDFs`, async()=>{
    const plugin = JSON.parse(fs.readFileSync('plugins/gogreenenergy.json'));
    const context = vm.createContext({window:{__billcraftGoGreen:{accounts:[{CustomerNo:'10',AccountId:'20'}]}},fetch:async(url, opts)=>{
      const realm = Object.entries(opts.headers).find(([key])=>key.toLowerCase()==='portal-realm')?.[1];
      if (realm !== 'synthetic-energy-realm') return {ok:false,status:500};
      return {ok:true,json:async()=>url.endsWith('get-document') ? {FileData:'JVBERi0test'} : {groupedInvoices:{R1:[row]},invoicesSum:1}};
    }});
    const capture = plugin.getDocuments.find(s=>s.variable==='currentInvoices');
    context.responses = [{status:200,method:'POST',postData:'{"Email":"test@example.invalid"}',requestHeaders:{[realmHeader]:'synthetic-energy-realm',Authorization:'Bearer test','X-XSRF-TOKEN':'synthetic-xsrf',Cookie:'must-not-copy'}}];
    vm.runInContext(`(${capture.findResponse})(responses)`, context);
    const extraction = plugin.getDocuments.find(s=>s.action==='extractAll');
    const invoices = await vm.runInContext(`(${extraction.script})()`, context);
    assert.equal(invoices.length,1);
    const pdf = await vm.runInContext(`(${extraction.forEach[0].script.replace('{{invoice.index}}','0')})()`, context);
    assert.equal(pdf,'JVBERi0test');
    const headers = context.window.__billcraftGoGreen.headers;
    assert.equal(headers.Authorization,'Bearer test');
    assert.equal(headers['X-XSRF-TOKEN'],'synthetic-xsrf');
    assert.equal(headers.Cookie,undefined);
  });
}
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

// Removing cookie handling must leave the visible banner blocking each flow.
const {JSDOM} = require('jsdom');
for (const flow of ['checkAuth','startAuth','getDocuments']) {
  test(`go green energy dismisses delayed cookies before ${flow} continues`, async()=>{
    const plugin=JSON.parse(fs.readFileSync('plugins/gogreenenergy.json'));
    const dom=new JSDOM('<div id="usercentrics-root"></div>',{runScripts:'outside-only'});
    const {window}=dom;
    const root=window.document.getElementById('usercentrics-root').attachShadow({mode:'open'});
    let required=true, clicks=0, reached=false;
    const install=()=>{
      root.innerHTML='<button data-testid="uc-deny-all-button">Nur notwendige Cookies</button><button data-testid="uc-accept-all-button">Alle akzeptieren</button>';
      root.querySelector('[data-testid="uc-deny-all-button"]').onclick=()=>{clicks++;required=false;root.innerHTML='';};
      root.querySelector('[data-testid="uc-accept-all-button"]').onclick=()=>assert.fail('Must not accept optional cookies');
      window.UC_UI={isInitialized:()=>true,isConsentRequired:()=>required};
    };
    for (const step of plugin[flow].slice(1)) {
      if(step.action!=='waitForCondition') { reached=true; assert.equal(required,false,'cookie window must close before continuing'); break; }
      const poll=window.eval(`(${step.script})`);
      assert.equal(await poll(),false,'wait for Usercentrics to load');
      install();
      assert.equal(await poll(),false,'click then wait for dismissal');
      assert.equal(await poll(),true);
      assert.equal(clicks,1);
      assert.equal(await poll(),true,'saved consent needs no further clicks');
    }
    assert.equal(reached,true);
    dom.window.close();
  });
}

// The portal ignores a submit that arrives before FriendlyCaptcha has finished.
const loginSteps = () => {
  const plugin = JSON.parse(fs.readFileSync('plugins/gogreenenergy.json'));
  const branch = plugin.startAuth.find(s=>s.action==='if' && s.then.some(t=>t.value==='{{credentials.password}}'));
  assert.ok(branch,'sign-in must fill the login form itself');
  return {plugin,branch};
};
const loginPage = () => new JSDOM('<form><input id="emailInput"><input id="passwordInput" type="password"><button type="submit">Kontrast</button><div class="frc-captcha"><button type="button" class="frc-button">Start</button><input type="hidden" class="frc-captcha-solution" value=".UNSTARTED"></div><button type="submit" class="custom-btn cta-button">Anmelden</button></form>',{runScripts:'outside-only'});
test('go green energy submits the login form only after the captcha is solved', ()=>{
  const {plugin,branch} = loginSteps();
  assert.equal(plugin.autofill,false,'background autofill submits before the captcha is solved');
  const {window} = loginPage();
  const {document} = window;
  assert.equal(window.eval(`(${branch.script})`)(),true);
  const typed = branch.then.filter(s=>s.action==='type');
  assert.deepEqual(typed.map(s=>s.value),['{{credentials.username}}','{{credentials.password}}']);
  for (const step of typed) document.querySelector(step.selector).value='synthetic';
  const submit = branch.then.find(s=>s.action==='if');
  assert.equal(window.eval(`(${submit.script})`)(),true);
  const [wait,click] = submit.then;
  assert.equal(wait.action,'waitForCondition');
  const ready = window.eval(`(${wait.script})`);
  const solution = document.querySelector('.frc-captcha-solution');
  let starts=0;
  document.querySelector('.frc-button').onclick=()=>{starts++;solution.value='.FETCHING';};
  assert.equal(ready(),false);
  assert.equal(starts,1,'starts an idle captcha');
  for (const pending of ['','.FETCHING','.UNFINISHED','.ERROR','.EXPIRED']) { solution.value=pending; assert.equal(ready(),false,pending); }
  assert.equal(starts,1);
  solution.value='synthetic-solution';
  const button = document.querySelector('.cta-button');
  button.disabled=true;
  assert.equal(ready(),false);
  button.disabled=false;
  assert.equal(ready(),true);
  assert.equal(click.action,'click');
  assert.equal(click.optional,false);
  assert.equal(document.querySelector(click.selector),button);
  window.close();
});
test('go green energy leaves sign-in to the user without saved credentials', ()=>{
  const {branch} = loginSteps();
  const {window} = loginPage();
  const submit = branch.then.find(s=>s.action==='if');
  assert.equal(window.eval(`(${submit.script})`)(),false);
  assert.ok(!submit.else);
  window.document.body.innerHTML='<a href="/rechnungen"></a>';
  assert.equal(window.eval(`(${branch.script})`)(),false,'skips the form when already signed in');
  window.close();
});
