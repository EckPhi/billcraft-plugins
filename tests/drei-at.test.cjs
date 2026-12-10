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
 const p=plugin();assert.equal(p.autofill,false);assert.equal(p.checkAuth.at(-1).selector,'#ebillcontent #loadButton');assert.equal(p.startAuth.at(-1).selector,p.checkAuth.at(-1).selector);
});
