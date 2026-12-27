// Test evidence is read-only. Decisions and inspection notes remain in the design area.
let testMode=false,testData=null,testView='attention',testCategory='all',testSearch='',testSelected=null,testPage=0,testMachine='',testLoad=0,testPending=0,testRender=0,testRunLoad=0;
const testEvidence=new Map(),testRunEvidence=new Map();
const testTitles={attention:'Recent failures',suites:'Latest suite runs',all:'All tests',history:'Run history'};
async function fetchTestJson(url){
 testPending++;
 try{const r=await fetch(url);const body=await r.json();if(!r.ok)throw Object.assign(new Error(body.error||r.statusText),{status:r.status});return body;}
 finally{testPending--;}
}
async function loadTestEvidence(data,test){
 if(test.history)return test;
 const key=data.version+':'+test.id;
 if(!testEvidence.has(key)){
  const pending=fetchTestJson('/api/test-evidence?version='+encodeURIComponent(data.version)+'&id='+encodeURIComponent(test.id));
  testEvidence.set(key,pending);
  while(testEvidence.size>100)testEvidence.delete(testEvidence.keys().next().value);
  pending.catch(()=>{if(testEvidence.get(key)===pending)testEvidence.delete(key);});
 }
 return testEvidence.get(key);
}
function inlineRunEvidence(runs,key){
 const matches=runs.filter(r=>(r.runKey??r.id)===key);
 return matches.length===1?matches[0]:null;
}
async function loadRunEvidence(data,runKey){
 if(Array.isArray(data.runs))return inlineRunEvidence(data.runs,runKey);
 const key=data.version+':'+runKey;
 if(!testRunEvidence.has(key)){
  const pending=(async()=>{
   testPending++;
   try{
    const r=await fetch('/api/test-run?version='+encodeURIComponent(data.version)+'&id='+encodeURIComponent(runKey));
    const body=await r.json();
    if(r.status===400||r.status===404)return null;
    if(!r.ok)throw Object.assign(new Error(body.error||r.statusText),{status:r.status});
    return body;
   }finally{testPending--;}
  })();
  testRunEvidence.set(key,pending);
  while(testRunEvidence.size>100)testRunEvidence.delete(testRunEvidence.keys().next().value);
  pending.catch(()=>{if(testRunEvidence.get(key)===pending)testRunEvidence.delete(key);});
 }
 return testRunEvidence.get(key);
}
function inlineTestRows(data,view,category,search,page){
 const match=r=>(category==='all'||r.category===category)&&[r.name,r.repository,r.suite,r.command,r.origin].join(' ').toLowerCase().includes(search.toLowerCase());
 const rows=data.tests.filter(match).filter(t=>view==='all'||!t.supersededBy&&(t.latest.status==='failed'||t.failures>1));
 const clamped=Math.min(Math.max(0,page),Math.max(0,Math.ceil(rows.length/100)-1));
 const start=clamped*100;
 const result={total:rows.length,page:clamped,pageSize:100,rows:rows.slice(start,start+100)};
 if(view==='attention'){
  const attention={historical:0,failed:0,passing:0,other:0};
  for(const test of rows)attention[testResultKind(test)]++;
  result.attention=attention;
 }
 return result;
}
async function loadTestRows(data,view,category,search,page){
 if(Array.isArray(data.tests))return inlineTestRows(data,view,category,search,page);
 const query=new URLSearchParams({version:data.version,view,category,q:search,page:String(page)});
 return fetchTestJson('/api/test-rows?'+query);
}
function inlineTestRuns(data,category,search){
 const match=r=>(category==='all'||r.category===category)&&[r.name,r.repository,r.suite,r.command,r.origin].join(' ').toLowerCase().includes(search.toLowerCase());
 return data.runs.filter(match);
}
async function loadTestRuns(data,category,search){
 if(Array.isArray(data.runs))return inlineTestRuns(data,category,search);
 const query=new URLSearchParams({version:data.version,category,q:search});
 return (await fetchTestJson('/api/test-runs?'+query)).runs;
}
function leaveTests(){testMode=false;testRender++;testRunLoad++;$('#test-monitor').hidden=true;$('#list').hidden=false;$('#detail').hidden=false;render();}
async function openTests(refresh=false,quiet=false,current=false,retried=false){if(quiet&&testPending)return;testMode=true;if(!quiet){testRender++;testRunLoad++;}$('#list').hidden=true;$('#detail').hidden=true;$('#test-monitor').hidden=false;
 if(!quiet){
  $('#nav').innerHTML='<h2>Test monitor</h2>'+Object.entries(testTitles).map(([k,v])=>`<button class="entry ${testView===k?'on':''}" data-test-view="${k}">${v}</button>`).join('');
  $('#nav').querySelectorAll('[data-test-view]').forEach(b=>b.onclick=()=>{testView=b.dataset.testView;testSelected=null;testPage=0;openTests();});
 }
 let changed=true;
 if(!testData||refresh){if(!quiet)$('#test-monitor').textContent='Loading retained test results…';testPending++;try{
  const query=new URLSearchParams();if(testMachine)query.set('machine',testMachine);if(testData?.machineFilter===testMachine)query.set('version',testData.version);if(current)query.set('current','1');
  const request=++testLoad,payload=await api('/api/test-history?'+query);if(request!==testLoad)return;
  changed=!payload.unchanged||JSON.stringify(testData?.warnings)!==JSON.stringify(payload.warnings);
  if(!payload.unchanged)testData={...payload.data,version:payload.version,machineFilter:testMachine};
  testData.sync=payload.sync;testData.warnings=payload.warnings;
 }catch(e){if(!quiet)$('#test-monitor').textContent='Could not read test history: '+e.message;return;}finally{testPending--;}}
 if(quiet&&!changed){const sync=$('#test-sync-status');if(sync&&testData.sync?.lastSuccess)sync.textContent=`Shared history last synchronized ${new Date(testData.sync.lastSuccess).toLocaleString()}. ${testData.sync.pending||0} bundles awaiting upload.`;return;}
  const inspecting=$('#test-monitor details[open]')||$('#test-run-detail')?.textContent.trim();
  if(testMode&&(!quiet||(!inspecting&&!document.activeElement?.matches('#test-monitor input,#test-monitor select,#test-monitor textarea'))))await renderTests(false,retried);}
// Refresh records first exchanges history with Nexus, then waits for an index of the evidence as it
// now stands; every other read shows the last index while it is updated. The minute's quiet refresh
// waits while the exchange holds testPending, so it cannot redraw the page underneath it.
async function syncTests(){
 testPending++;$('#test-monitor').textContent='Synchronizing test history with Nexus…';
 try{await fetch('/api/test-sync',{method:'POST',headers:{'Content-Type':'application/json'}});}catch(e){}finally{testPending--;}
 // The exchange can take minutes. A person who has left the page meanwhile stays where they are.
 if(testMode)await openTests(true,false,true);else testData=null;
}
function testResultKind(test){
 if(test.supersededBy)return 'retired';
 if(test.latest.status==='failed')return test.latest.origin==='Historical failure bundle'?'historical':'failed';
 return test.latest.status==='passed'?'passing':'other';
}
function testResultLabel(test){
 return {retired:'Not run since',historical:'Historical failure',failed:'Failed — latest recorded',passing:'Passing — latest recorded'}[testResultKind(test)]||test.latest.status;
}
function testAttentionSummary(tests){
 const counts=Array.isArray(tests)?{historical:0,failed:0,passing:0,other:0}:{historical:0,failed:0,passing:0,other:0,...tests};
 if(Array.isArray(tests))for(const test of tests)counts[testResultKind(test)]++;
 const failing=counts.historical+counts.failed, tests_=n=>n===1?'1 test':`${n} tests`;
 return `${tests_(failing)} failing in the latest run · ${tests_(counts.passing)} passing now, after failing at least twice in the last 20 runs${counts.other?` · ${tests_(counts.other)} with another latest result, after failing at least twice`:''}`;
}
function testNote(){
 return '<p class="note">Each row is one test, read from its recorded runs. Nothing here reruns today’s code. '
  +(testView==='attention'?'A test is listed when its latest run failed, or when it failed at least twice in its last 20 runs. ':'')
  +'Last 20 shows those runs newest first, counting first attempts and not retries. A “Historical failure” is known only from a kept failed-build workspace, which records failures but never passes. '
  +'“Not run since” marks a test that a later complete run of its suite no longer contains, because it was renamed or removed, or because it is reported only when it fails.'
  +(testView==='attention'?' Recent failures leaves those tests out.':'')+'</p>';
}
async function renderTests(revealSelection=false,retried=false){
 const request=++testRender;
 testRunLoad++;
 const scroll=$('#test-monitor').scrollTop;
 const d=testData, match=r=>(testCategory==='all'||r.category===testCategory)&&[r.name,r.repository,r.suite,r.command,r.origin].join(' ').toLowerCase().includes(testSearch.toLowerCase());
 const table=(heads,rows)=>`<div class="test-table"><table><thead><tr>${heads.map(h=>`<th>${h}</th>`).join('')}</tr></thead><tbody>${rows.join('')}</tbody></table></div>`;
 const counts=c=>`${c.passed||0} passed · ${c.failed||0} failed · ${c.skipped||0} skipped${c['not run']?` · ${c['not run']} not run`:''}`;
 const date=s=>s&&!Number.isNaN(new Date(s).getTime())?esc(new Date(s).toLocaleString()):'Date unavailable';
 const host=r=>`<span class="test-machine-label" title="${esc(r.machine?[r.machine.label,r.machine.id,r.machine.attribution||'Executed on this machine'].join(' · '):'Origin unavailable')}">${esc(r.machine?.label||'Unknown machine')}</span>`;
 const status=(s,label=s)=>`<span class="chip ${s==='failed'?'needs-fix':s==='passed'?'passed':''}">${esc(label)}</span>`;
 const latest=t=>t.supersededBy?`${status('',Number.isNaN(new Date(t.latest.at).getTime())?'Not run since an unknown date':`Not run since ${new Date(t.latest.at).toLocaleString()}`)}`:`${status(t.latest.status,testResultLabel(t))}<br><span class="note">${date(t.latest.at)}</span>`;
 const runLink=id=>`<button class="test-link" data-test-run="${esc(id)}">View run evidence</button>`;
 const renderRunDetail=r=>!r?'<h3>Run evidence</h3><p>These records do not include this run.</p>':`<h3>Run evidence</h3><p>${esc(r.repository)} · ${esc(r.origin)} · ${date(r.at)} · ${host(r)}</p><pre>${esc(JSON.stringify(r,null,2))}</pre>`;
 let content='';
 if(testView==='suites'){
 const cats=d.categories.filter(c=>testCategory==='all'||testCategory===c.name);
 content='<h3>Tests by category</h3><p class="note">Known tests are distinct named test configurations ever recorded. Category counts use each known test’s latest recorded result; dates can differ. Suite rows show the latest execution, which may cover a selected subset. Counts use first attempts; recovered retries are shown in test details. Missing counts are unknown, not zero passes. Search below filters suite rows; category totals cover the selected category.</p>'+table(['Category','Known tests','Ran','Passed','Latest recorded failures','Skipped','Suites without counts','Reused summaries'],cats.map(c=>`<tr><td>${esc(c.name)}</td><td>${c.known}</td><td>${(c.counts.passed||0)+(c.counts.failed||0)}</td><td>${c.counts.passed||0}</td><td>${c.counts.failed||0}</td><td>${c.counts.skipped||0}</td><td>${c.unavailable}</td><td>${c.reused}</td></tr>`));
 content+='<h3>Latest results by suite</h3>'+table(['Suite','Latest outcome','Test counts','Recorded','Machine','Evidence'],d.suites.filter(match).map(s=>`<tr><td>${esc(s.repository)}<br>${esc(s.name)}</td><td>${status(s.outcome)}</td><td>${s.known?counts(s.counts):'Unavailable'}</td><td>${date(s.at)}</td><td>${host(s)}</td><td>${runLink(s.runKey??s.run)}</td></tr>`));
 }else if(testView==='history'){
 let runs=[];
 if(Array.isArray(d.runs)){runs=inlineTestRuns(d,testCategory,testSearch);}
 else{try{runs=await loadTestRuns(d,testCategory,testSearch);}catch(e){if(request!==testRender||testData!==d||!testMode)return;if(e.status===409&&!retried){await openTests(true,false,false,true);return;}$('#test-monitor').textContent='Could not read test history: '+e.message;return;}}
 if(request!==testRender||testData!==d||!testMode)return;
 content=table(['Run','Outcome','Recorded counts','Recorded','Machine','Evidence'],runs.map(r=>`<tr><td>${esc(r.repository)}<br><span class="note">${esc(r.origin)}${r.retryOf?' · linked retry':''}</span></td><td>${status(r.outcome)}</td><td>${Object.keys(r.counts).length?counts(r.counts):'Unavailable'}</td><td>${date(r.at)}</td><td>${host(r)}</td><td>${runLink(r.runKey??r.id)}</td></tr>`));
 }else{
 let pageData;
 if(Array.isArray(d.tests)){pageData=inlineTestRows(d,testView,testCategory,testSearch,testPage);}
 else{try{pageData=await loadTestRows(d,testView,testCategory,testSearch,testPage);}catch(e){if(request!==testRender||testData!==d||!testMode)return;if(e.status===409&&!retried){await openTests(true,false,false,true);return;}$('#test-monitor').textContent='Could not read test history: '+e.message;return;}}
 if(request!==testRender||testData!==d||!testMode)return;
 testPage=pageData.page;
 const total=pageData.total,pageSize=pageData.pageSize||100,start=testPage*pageSize,pageRows=pageData.rows;
 const selected=pageRows.find(t=>t.id===testSelected)||pageRows[0];testSelected=selected?.id;
 const paging=total>pageSize?`<p class="test-controls"><button id="test-prev" ${testPage===0?'disabled':''}>Previous 100</button><span>${start+1}–${Math.min(start+pageSize,total)} of ${total} tests</span><button id="test-next" ${start+pageSize>=total?'disabled':''}>Next 100</button></p>`:'';
 content=(testView==='attention'?`<p id="test-attention-summary">${testAttentionSummary(pageData.attention)}</p>`:'')+testNote()+paging+table(['Test','Latest recorded result','Failed first attempts','Last 20 (newest → oldest)'],pageRows.map((t,n)=>`<tr class="${t.id===testSelected?'test-selected':''}"><td><button class="test-link" data-test-id="${esc(t.id)}">${start+n+1}. ${esc(t.name)}</button><br><span class="note">${esc(t.repository)} · ${esc(t.suite)}</span></td><td>${latest(t)}<br><span class="note">${host(t.latest)}</span></td><td>${t.failures}/${t.attempts}</td><td>${(t.recent||t.history.filter(h=>!h.retryOf).slice(0,20)).map(h=>status(h.status)).join(' ')}</td></tr>`));
 if(!total)content+='<p class="empty">No recorded tests match these filters.</p>';
 let history=[];
 if(selected){try{history=(await loadTestEvidence(d,selected)).history;}catch(e){if(request!==testRender||testData!==d||!testMode)return;if(e.status===409&&!retried){await openTests(true,false,false,true);return;}$('#test-monitor').textContent='Could not read test history: '+e.message;return;}}
 if(selected)content+=`<section class="test-detail" aria-labelledby="test-detail-title"><div class="item-heading"><h2 id="test-detail-title" tabindex="-1">${esc(selected.name)}</h2><span class="item-position">${start+pageRows.indexOf(selected)+1}/${total}</span></div><p>${esc(selected.repository)} · ${esc(selected.suite)}</p><p>${latest(selected)}</p><p>${selected.recovered} recoveries on retry</p>`+table(['Recorded','Machine','Outcome','Source','Failure / evidence'],history.slice(0,40).map(h=>`<tr><td>${date(h.at)}${h.retryOf?'<br>Linked retry':''}</td><td>${host(h)}</td><td>${status(h.status)}</td><td><details><summary>Source identity</summary><pre>${esc(JSON.stringify(h.source,null,2)||'Unavailable')}</pre></details></td><td>${esc(h.message)}${h.attemptRecords?.length>1?`<details><summary>${h.attemptRecords.length} attempts / repeats</summary>${h.attemptRecords.map(a=>`<p>Repeat ${esc((a.repeat||0)+1)}, attempt ${esc((a.retry||0)+1)}: ${status(a.status)} ${esc(a.message)}</p>`).join('')}</details>`:''}<br>${runLink(h.runKey??h.run)}</td></tr>`))+'</section>';
 }
 if(request!==testRender||testData!==d||!testMode)return;
 const search=$('#test-search'),selection=search&&document.activeElement===search?[search.selectionStart,search.selectionEnd]:null;
 $('#test-monitor').innerHTML=`<div class="test-heading"><h2>${testTitles[testView]}</h2><button id="test-refresh">Refresh records</button></div><div class="test-controls"><input id="test-search" type="search" aria-label="Search tests" placeholder="Search tests, suites, repositories" value="${esc(testSearch)}"><select id="test-category" aria-label="Test category"><option value="all">All categories</option>${d.categories.map(c=>`<option ${c.name===testCategory?'selected':''}>${esc(c.name)}</option>`).join('')}</select><select id="test-machine" aria-label="Test machine"><option value="">All machines</option>${(d.machines||[]).map(m=>`<option value="${esc(m.id)}" ${m.id===testMachine?'selected':''}>${esc(m.label)} (${esc(m.id.slice(0,6))})</option>`).join('')}</select></div>${d.sync?.lastSuccess?`<p class="note" id="test-sync-status">Shared history last synchronized ${date(d.sync.lastSuccess)}. ${d.sync.pending||0} bundles awaiting upload.</p>`:''}${d.warnings.length?`<details><summary>Evidence limitations (${d.warnings.length})</summary>${d.warnings.map(esc).join('<br>')}</details>`:''}${content}<div id="test-run-detail"></div>`;
 $('#test-monitor').scrollTop=scroll;
 if(selection){$('#test-search').focus();$('#test-search').setSelectionRange(...selection);}
 if(revealSelection&&$('#test-detail-title')){$('#test-detail-title').focus({preventScroll:true});$('.test-detail').scrollIntoView({block:'start',behavior:'instant'});}
 for(const [id,delta] of [['test-prev',-1],['test-next',1]])if($('#'+id))$('#'+id).onclick=()=>{testPage+=delta;testSelected=null;renderTests();$('#test-monitor').scrollTo(0,0);};
 $('#test-refresh').onclick=()=>syncTests();
 $('#test-machine').onchange=e=>{testMachine=e.target.value;testSelected=null;testPage=0;openTests(true);};
 $('#test-category').onchange=e=>{testCategory=e.target.value;testSelected=null;testPage=0;renderTests();};
 $('#test-search').oninput=e=>{testSearch=e.target.value;testPage=0;afterTyping(()=>{if(testMode)renderTests();});};
 $('#test-monitor').querySelectorAll('[data-test-id]').forEach(b=>b.onclick=()=>{testSelected=b.dataset.testId;renderTests(true);});
 $('#test-monitor').querySelectorAll('[data-test-run]').forEach(b=>b.onclick=()=>{
  const runRequest=++testRunLoad;
  if(Array.isArray(d.runs)){
   const r=inlineRunEvidence(d.runs,b.dataset.testRun);
   $('#test-run-detail').innerHTML=renderRunDetail(r);
   $('#test-run-detail').scrollIntoView({block:'start'});
   return;
  }
  $('#test-run-detail').innerHTML='<h3>Run evidence</h3><p>Loading run evidence…</p>';
  $('#test-run-detail').scrollIntoView({block:'start'});
  loadRunEvidence(d,b.dataset.testRun).then(r=>{
   if(runRequest!==testRunLoad||testData!==d||!testMode)return;
   $('#test-run-detail').innerHTML=renderRunDetail(r);
   $('#test-run-detail').scrollIntoView({block:'start'});
  },async e=>{
   if(runRequest!==testRunLoad||testData!==d||!testMode)return;
   if(e.status===409&&!retried){await openTests(true,false,false,true);return;}
   $('#test-run-detail').innerHTML=`<h3>Run evidence</h3><p>Could not read run evidence: ${esc(e.message)}</p>`;
  });
 });
}
$('#testsButton').onclick=()=>openTests();$('#designButton').onclick=leaveTests;

setInterval(()=>{if(testMode&&!document.hidden)openTests(true,true);},60000);
