const {test}=require('node:test');
const assert=require('node:assert/strict');
const fs=require('node:fs');
const {JSDOM}=require('jsdom');
const plugin=()=>JSON.parse(fs.readFileSync('plugins/drei-at.json','utf8'));
const row=(id='TEST-1',date='23.11.2026',amount='22.65')=>`<div class="accordion-group"><div class="accright">Gesamtbetrag brutto: ${amount}€</div><table><tr><td><strong>Rechnungsnummer:</strong><a>Info</a><br>${id}</td></tr><tr><td><strong>Rechnungsdatum:</strong><br>${date}</td></tr><tr><td><a href="displayEbill.do?id=testpdf">Rechnung als PDF</a></td></tr><tr><td><a href="displayEbill.do?id=details">EVN als PDF</a></td></tr></table></div>`;
function browser(html=row(),page=1,next=false){
 const dom=new JSDOM(`<div id="ebillcontent"><div id="dates"><select id="y_from"><option>2019</option><option>2026</option></select><select id="y_to"><option>2019</option><option>2026</option></select><select id="m_from"><option value="01">Jan</option><option value="12">Dec</option></select><select id="m_to"><option value="01">Jan</option><option value="12">Dec</option></select><input id="m_invoiceNumber" value="saved"><a id="loadButton"></a></div><div id="invoiceContent">${html}</div><div id="pagingButtons" style="display:${next||page>1?'block':'none'}"><span id="thePages"><button id="cp${page}" class="active disabled">${page}</button>${next?`<button id="cp${page+1}">${page+1}</button>`:''}</span></div></div>`,{url:'https://www.drei.at/selfcare/restricted/toEbill.do',runScripts:'outside-only'});
 return {window:dom.window,run:s=>dom.window.eval(`(${s.replaceAll('{{startDate.iso}}','2010-01-01T00:00:00.000Z').replaceAll('{{currentDate.iso}}','2026-12-10T00:00:00.000Z')})()`),close:()=>dom.window.close()};
}
const extraction=()=>plugin().getDocuments.find(s=>s.action==='extractAll');
const init=()=>plugin().getDocuments.find(s=>s.action==='runJs').script.replaceAll('{{startDate.iso}}','2010-01-01T00:00:00.000Z').replaceAll('{{currentDate.iso}}','2026-12-10T00:00:00.000Z');
function collect(html){const b=browser(html);try{return JSON.parse(JSON.stringify(b.run(extraction().script)));}finally{b.close();}}
test('Drei extracts original invoice PDF, actual invoice date and gross amount',()=>{
 assert.deepEqual(collect(),[{id:'TEST-1',date:'2026-11-23',total:'22.65 EUR',type:'invoice',url:'https://www.drei.at/selfcare/restricted/displayEbill.do?id=testpdf'}]);
 assert.equal(collect(row('CREDIT','29.02.2024','-1.234,56'))[0].total,'-1234.56 EUR');
 assert.equal(collect(row('CREDIT','29.02.2024','-1.234,56'))[0].type,'refund');
});
test('Drei accepts explicit empty results, rejects errors and expired pages',()=>{
 assert.deepEqual(collect('<div class="sc-header"><h4>Es sind keine Rechnungen vorhanden.</h4></div>'),[]);
 assert.throws(()=>collect('<div class="sc-header">Fehler aufgetreten</div>'),/result/i);
 const b=browser();try{b.window.document.querySelector('#dates').remove();assert.throws(()=>b.run(extraction().script),/sign.in|session/i);}finally{b.close();}
});
test('Drei rejects invalid metadata and unsafe or missing original PDF links',()=>{
 for(const html of [row('TEST','31.02.2026'),row('TEST','23.11.2026','oops'),row('').replace('displayEbill.do?id=testpdf','https://example.invalid/file'),row().replace('Rechnung als PDF','EVN als PDF')]) assert.throws(()=>collect(html));
 assert.throws(()=>collect(row().replace('displayEbill.do?id=testpdf','https://example.invalid/file')),/PDF/i);
 assert.throws(()=>collect(row()+row()),/duplicate/i);
});
test('Drei loads available history and awaits AJAX pagination to its last page',async()=>{
 const b=browser();try{
 const calls=[];b.window.showInvoiceRange=action=>{calls.push(action);b.window.setTimeout(()=>{
 b.window.document.querySelector('#invoiceContent').innerHTML=row(action==='cp2'?'TEST-2':'TEST-1');
 b.window.document.querySelector('#pagingButtons').style.display='block';
 b.window.document.querySelector('#thePages').innerHTML=action==='cp2'?'<button id="cp1">1</button><button class="active disabled" id="cp2">2</button>':'<button class="active disabled" id="cp1">1</button><button id="cp2">2</button>';
 },1);};
 await b.run(init());assert.equal(b.window.document.querySelector('#y_from').value,'2019');assert.equal(b.window.document.querySelector('#m_invoiceNumber').value,'');
 assert.equal(await b.run(extraction().pagination.script),true);assert.equal(b.run(extraction().script)[0].id,'TEST-2');assert.equal(await b.run(extraction().pagination.script),false);assert.deepEqual(calls,['fp','cp2']);
 }finally{b.close();}
});
test('Drei rejects stale AJAX responses, timeout and page overflow',async()=>{
 const b=browser(row(),100,true);try{
 await assert.rejects(b.run(extraction().pagination.script),/100 pages/i);
 b.window.showInvoiceRange=()=>{b.window.document.querySelector('#invoiceContent').innerHTML=row();};
 await assert.rejects(b.run(init()),/requested page/i);
 const timer=b.window.setTimeout.bind(b.window);b.window.setTimeout=(fn,ms)=>timer(fn,ms===20000?1:ms);b.window.showInvoiceRange=()=>{};
 await assert.rejects(b.run(init()),/finish loading/i);
 }finally{b.close();}
});
test('Drei auth requires invoice access beyond login and Kundenkennwort',()=>{
 const p=plugin();assert.equal(p.checkAuth.at(-1).selector,'#ebillcontent #loadButton');assert.equal(p.startAuth.at(-1).selector,p.checkAuth.at(-1).selector);
});

test('Drei login targets credentials and waits for CAPTCHA readiness before submitting',()=>{
 const p=plugin();
 const dom=new JSDOM('<form id="ssoForm"><input id="ssoUsername"><input id="ssoPassword" type="password"><button class="frc-button" type="button">Hier klicken</button><button id="ssoSubmitButton" disabled>Einloggen</button></form>',{runScripts:'outside-only'});
 try {
  const doc=dom.window.document;
  assert.equal(p.autofill,false,'generic password autofill must not reuse the login password for Kundenkennwort');
  const login=p.startAuth.find(s=>s.action==='if');
  const fields=login.then.filter(s=>s.action==='type');
  assert.deepEqual(fields.map(s=>[doc.querySelector(s.selector).id,s.value]),[['ssoUsername','{{credentials.username}}'],['ssoPassword','{{credentials.password}}']]);
  assert.equal(dom.window.eval(`(${login.script})()`),true);
  const ready=login.then.find(s=>s.action==='waitForCondition');
  const check=()=>dom.window.eval(`(${ready.script})()`);
  assert.equal(check(),false);
  doc.querySelector('#ssoUsername').value='test-phone';
  doc.querySelector('#ssoPassword').value='test-password';
  assert.equal(check(),false);
  doc.querySelector('#ssoSubmitButton').disabled=false;
  assert.equal(check(),true);
  doc.querySelector('#ssoPassword').value='';
  assert.equal(check(),false);
 } finally {dom.window.close();}
});

function accountAuth(savedPassword, authenticated=false) {
 const p=plugin();
 const dom=new JSDOM(authenticated?'<div id="ebillcontent"><button id="loadButton"></button></div>':'<form id="authForm"><input id="password" type="password"><button type="submit">Absenden</button></form>',{runScripts:'outside-only'});
 const {window}=dom;
 let submitted=null;
 window.document.querySelector('form')?.addEventListener('submit',e=>{e.preventDefault();submitted=window.document.querySelector('#password').value;});
 const evaluate=script=>window.eval(`(${script})()`);
 function steps(list) {
  for(const s of list) {
   if(s.action==='if') steps(evaluate(s.script)?s.then:s.else||[]);
   else if(s.action==='type') window.document.querySelector(s.selector).value=s.value.replaceAll('{{config.kundenkennwort}}',()=>savedPassword);
   else if(s.action==='click') window.document.querySelector(s.selector).click();
   else throw new Error('Unexpected account authentication step: '+s.action);
  }
 }
 try {
  const ready=p.startAuth.find(s=>s.action==='waitForCondition' && s.script.includes('#authForm'));
  assert.ok(ready,'must wait for account authentication or invoice access after login');
  assert.equal(evaluate(ready.script),true);
  const auth=p.startAuth.find(s=>s.action==='if' && s.script.includes('#authForm'));
  assert.ok(auth,'must handle the separate Kundenkennwort form');
  steps([auth]);
  return submitted;
 } finally {window.close();}
}
test('Drei submits the configured Kundenkennwort without treating it as JavaScript',()=>{
 assert.equal(plugin().configSchema.kundenkennwort?.type,'password');
 const password=`special'"\\password123`;
 assert.equal(accountAuth(password),password);
});
test('Drei leaves missing Kundenkennwort for manual entry and skips an authenticated page',()=>{
 assert.equal(accountAuth(''),null);
 assert.equal(accountAuth('saved-account-password',true),null);
});

for (const flow of ['checkAuth','startAuth','getDocuments']) {
 test(`Drei rejects delayed optional cookies in ${flow}`,()=>{
  const step=plugin()[flow][1];
  assert.equal(step.action,'waitForCondition','handle cookies immediately after navigation');
  const dom=new JSDOM('<div id="authForm"></div>',{runScripts:'outside-only'});
  const {window}=dom;
  try {
   const check=()=>window.eval(`(${step.script})()`);
   assert.equal(check(),false,'wait for a delayed cookie manager');
   let closed=false;
   window.OneTrust={IsAlertBoxClosed:()=>closed};
   window.document.body.insertAdjacentHTML('beforeend','<div id="onetrust-banner-sdk"><button id="onetrust-reject-all-handler">Nur notwendige Cookies</button><button id="onetrust-accept-btn-handler">Alle Cookies</button></div><div class="onetrust-pc-dark-filter"></div>');
   window.document.querySelector('#onetrust-accept-btn-handler').onclick=()=>assert.fail('Must not accept optional cookies');
   window.document.querySelector('#onetrust-reject-all-handler').onclick=()=>{
    closed=true;
    window.document.querySelector('#onetrust-banner-sdk').style.display='none';
    window.document.querySelector('.onetrust-pc-dark-filter').style.display='none';
   };
   assert.equal(check(),false,'wait until dismissal has taken effect');
   assert.equal(closed,true);
   assert.equal(check(),true);
   delete window.OneTrust;
   window.document.body.innerHTML='<form id="ssoForm"></form>';
   assert.equal(check(),true,'the MeinDrei login page uses essential cookies without a consent banner');
  } finally {window.close();}
 });
}
