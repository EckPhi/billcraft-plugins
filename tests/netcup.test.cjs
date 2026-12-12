const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const {JSDOM} = require('jsdom');
const fixture = name => fs.readFileSync(`tests/fixtures/netcup/${name}.html`, 'utf8');
const plugin = () => JSON.parse(fs.readFileSync('plugins/netcup.json','utf8'));
function browser(html=fixture('invoices'), authenticated=true) {
  const dom=new JSDOM(`<!doctype html>${authenticated?'<a href="/run/logout.php">Abmelden</a>':''}<form id="searchForm"><input id="search" value="saved-search"><input id="datefrom" value="10.12.2025"><input id="dateto" value="10.12.2026"><select id="entrysperpage"><option>10</option><option>50</option></select></form><div id="content2">${html}</div>`,{url:'https://www.customercontrolpanel.de/rechnungen.php',runScripts:'outside-only'});
  return {dom,window:dom.window,run:script=>dom.window.eval(`(${script})()`)};
}
const extraction = () => plugin().getDocuments.find(s=>s.action==='extractAll');
const initialize = () => plugin().getDocuments.find(s=>s.action==='runJs').script
  .replaceAll('{{startDate.iso}}','2010-01-01T00:00:00.000Z')
  .replaceAll('{{currentDate.iso}}','2026-12-10T00:00:00.000Z');
function collect(html,auth=true) {
  const b=browser(html,auth);
  try {return JSON.parse(JSON.stringify(b.run(extraction().script)));}
  finally {b.window.close();}
}
test('Netcup reads invoice dates, gross EUR totals and original PDF links',()=>{
  const rows=collect();
  assert.deepEqual(rows.map(({id,date,total,type,url})=>({id,date,total,type,url})),[
    {id:'nc-TEST-1',date:'2024-02-29',total:'1234.56 EUR',type:'invoice',url:'https://www.customercontrolpanel.de/pdf.php?id=1001'},
    {id:'gs-TEST-2',date:'2026-12-02',total:'-12.40 EUR',type:'refund',url:'https://www.customercontrolpanel.de/pdf.php?id=1002'}
  ]);
});
test('Netcup distinguishes an explicit empty history from failure and expired sign-in',()=>{
  assert.deepEqual(collect(fixture('empty')),[]);
  assert.throws(()=>collect('<div class="alert alert-danger">Session expired</div>'),/result|session|sign.in/i);
  assert.throws(()=>collect(fixture('invoices'),false),/sign.in|session/i);
});
test('Netcup accepts the portal empty date-range response',()=>{
  assert.deepEqual(collect(fixture('empty-date-range')),[]);
  assert.throws(()=>collect(fixture('empty-date-range').replace('Im ausgewählten Zeitraum haben Sie keine Rechnungen.','Ihre Sitzung ist abgelaufen.')),/result|session|sign.in/i);
});
test('Netcup rejects impossible dates, malformed amounts, and external download links',()=>{
  assert.throws(()=>collect(fixture('invoices').replace('29.02.2024','31.02.2026')),/date/i);
  assert.throws(()=>collect(fixture('invoices').replace('1.234,56','unknown')),/amount/i);
  assert.throws(()=>collect(fixture('invoices').replace('pdf.php?id=1001','https://example.invalid/pdf.php?id=1001')),/PDF|download|origin/i);
});
test('Netcup fails on unexpected invoice layouts and removes duplicate PDF rows',()=>{
  assert.throws(()=>collect(fixture('invoices').replace('Rechnungsnummer','Unknown')),/layout|header/i);
  const html=fixture('invoices');
  const row=html.match(/<tbody>\s*(<tr>.*?<\/tr>)/s)[1];
  assert.equal(collect(html.replace('</tbody>',`${row}</tbody>`)).length,2);
});
test('Netcup resets the portal date/search defaults and waits for each AJAX page',async()=>{
  const b=browser();const calls=[];
  try {
    b.window.listInvoice=page=>{calls.push(page);b.window.document.querySelector('#content2').innerHTML=fixture(page===2?'last-page':'invoices');};
    await b.run(initialize());
    assert.equal(b.window.document.querySelector('#datefrom').value,'01.01.2010');
    assert.equal(b.window.document.querySelector('#dateto').value,'10.12.2026');
    assert.equal(b.window.document.querySelector('#search').value,'');
    assert.equal(b.window.document.querySelector('#entrysperpage').value,'50');
    assert.equal(b.run(extraction().script).length,2);
    assert.equal(await b.run(extraction().pagination.script),true);
    assert.equal(b.run(extraction().script)[0].id,'nc-TEST-3');
    assert.equal(await b.run(extraction().pagination.script),false);
    assert.deepEqual(calls,[1,2]);
  } finally {b.window.close();}
});
test('Netcup verifies that an AJAX response actually reached the requested page',async()=>{
  const b=browser();
  try {
    b.window.listInvoice=()=>{b.window.document.querySelector('#content2').innerHTML=fixture('invoices');};
    await b.run(initialize());
    await assert.rejects(b.run(extraction().pagination.script),/page|pagination/i);
  } finally {b.window.close();}
});
test('Netcup authentication waits for a signed-in marker beyond the 2FA challenge',()=>{
  const p=plugin();
  assert.equal(p.startAuth.at(-1).action,'waitForElement');
  assert.equal(p.startAuth.at(-1).selector,'a[href="/run/logout.php"]');
  for(const body of ['<input name="ccp_user"><input name="ccp_password">','<input autocomplete="one-time-code">']) {
    const b=browser(body,false);
    assert.equal(b.window.document.querySelector(p.startAuth.at(-1).selector),null);
    b.window.close();
  }
});
test('Netcup locates the TAN field on the second authentication page',()=>{
  const b=browser('<input placeholder="TAN">',false);
  try {
    const selector=plugin().autofill.otp?.selector;
    assert.ok(selector,'Netcup needs an explicit TAN selector');
    assert.equal(b.window.document.querySelector(selector)?.getAttribute('placeholder'),'TAN');
  } finally {b.window.close();}
});
test('Netcup keeps separately displayed reminder fees out of the invoice total',()=>{
  const html=fixture('invoices').replace('1.234,56&nbsp; Euro','1.234,56&nbsp; Euro <span class="red">+ 2,50&nbsp; Euro Mahnkosten</span>');
  assert.equal(collect(html)[0].total,'1234.56 EUR');
  assert.throws(()=>collect(html.replace('Mahnkosten','Unexpected charge')),/amount/i);
});
test('Netcup rejects pagination beyond the runner limit before silently truncating',async()=>{
  const b=browser();
  try {
    b.window.listInvoice=()=>{b.window.document.querySelector('#content2').innerHTML=fixture('invoices');};
    await b.run(initialize());
    const pager=b.window.document.querySelector('#content2 ul.pagination');
    pager.querySelector('li.active').textContent='100';
    [...pager.querySelectorAll('a')].find(a=>a.textContent==='>').setAttribute('onclick','listInvoice(101);');
    await assert.rejects(b.run(extraction().pagination.script),/100 pages/i);
  } finally {b.window.close();}
});
test('Netcup waits for delayed AJAX completion and rejects an AJAX timeout',async()=>{
  const b=browser();
  try {
    let completed=false;
    b.window.listInvoice=()=>b.window.setTimeout(()=>{b.window.document.querySelector('#content2').innerHTML=fixture('invoices');completed=true;},5);
    const pending=b.run(initialize());
    await Promise.resolve();
    assert.equal(completed,false);
    await pending;
    assert.equal(completed,true);
    const originalTimer=b.window.setTimeout.bind(b.window);
    b.window.setTimeout=(fn,ms)=>originalTimer(fn,ms===20000?1:ms);
    b.window.listInvoice=()=>{};
    await assert.rejects(b.run(initialize()),/did not finish loading/i);
  } finally {b.window.close();}
});
test('Netcup rejects conflicting duplicate invoice metadata',()=>{
  const html=fixture('invoices');
  const row=html.match(/<tbody>\s*(<tr>.*?<\/tr>)/s)[1];
  assert.throws(()=>collect(html.replace('</tbody>',`${row.replace('1.234,56','1.235,56')}</tbody>`)),/conflicting/i);
  assert.throws(()=>collect(html.replace('</tbody>',`${row.replaceAll('1001','1009')}</tbody>`)),/multiple PDF/i);
});
