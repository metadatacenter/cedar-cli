import {test} from 'node:test';
import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import {runInNewContext} from 'node:vm';

const page=readFileSync(new URL('../assets/ui-review-board/index.html',import.meta.url),'utf8');
const saving=page.slice(page.indexOf('let screenNoteWrites='),page.indexOf('function render()'));
const monitor=readFileSync(new URL('../assets/ui-review-board/test-monitor.js',import.meta.url),'utf8');
const script=page.slice(page.indexOf('<script>')+'<script>'.length,page.indexOf('</script>'));
const settle=async()=>{for(let turn=0;turn<20;turn++)await Promise.resolve();};

// The whole page script over a document that records what each element is given. `respond` answers
// each request with a body, a promise of one, or an Error the server would report.
async function board(respond,index={}){
  const elements=new Map(),alerts=[],timers=[];
  const element=selector=>{
    if(!elements.has(selector))elements.set(selector,{innerHTML:'',textContent:'',value:'',defaultValue:'',dataset:{},querySelectorAll:()=>[],
      querySelector:()=>null,addEventListener:()=>{},scrollIntoView:()=>{},focus:()=>{},setSelectionRange:()=>{},
      classList:{add:()=>{},remove:()=>{},toggle:()=>{},contains:()=>false}});
    return elements.get(selector);
  };
  const absent=new Set(['#screen-note','#screen-note-status']);
  const context={URLSearchParams,Image:class{},alert:message=>alerts.push(message),
    setTimeout:draw=>timers.push(draw),clearTimeout:id=>{if(id)timers[id-1]=null;},
    localStorage:{getItem:()=>null,setItem:()=>{}},
    document:{addEventListener:()=>{},activeElement:null,querySelector:selector=>absent.has(selector)?null:element(selector)},
    fetch:async(path,options)=>{
      const body=path==='/api/index'?{runs:[],decisions:[],answers:{issues:{},links:{}},...index}:
        await respond(path,options&&JSON.parse(options.body));
      return body instanceof Error?{ok:false,json:async()=>({error:body.message})}:{ok:true,json:async()=>body};
    }};
  runInNewContext(script,context);
  await settle();
  const read=expression=>runInNewContext(expression,context);
  const note=value=>Object.assign(element('#note'),{value,defaultValue:''});
  return {context,element,alerts,read,note,pause:()=>timers.splice(0).forEach(draw=>draw?.())};
}
const deferred=()=>{let resolve;const promise=new Promise(done=>{resolve=done;});return {promise,resolve};};
const review=(id,title)=>({run:id,app:'designer',states:[],items:[{id:id+'/F1',title,status:'confirmed',occurrences:[],images:[],matches:[]}]});
const capture=(id,app,screens)=>({id,app,name:app,updated:'2026-12-01T10:00:00',status:'complete',states:1,required:1,missing:[],problems:[],
  build:'',choices:[],coverageRows:[],screens});

test('values a capture supplies are escaped wherever the page shows them',async()=>{
  const mark='"><img src=x onerror=alert(1)>';
  const page=await board(async()=>({captures:[capture('one',mark,[{id:'state',title:'State',group:'Editing',width:mark,
    viewport:{width:mark,height:mark},change:'new',src:'/image?path=a.png',evidenceId:'e'}])]}));
  await page.context.openScreens('chromium');
  for(const area of ['#list','#detail']){
    assert.match(page.element(area).innerHTML,/&lt;img src=x/);
    assert.doesNotMatch(page.element(area).innerHTML,/<img src=x/,area);
  }
});

test('a review that arrives late does not replace a later choice',async()=>{
  const slow=deferred(),page=await board(async path=>path.includes('slow')?slow.promise:review('coordinated/quick','Quick'));
  const first=page.context.openRun('coordinated/slow');
  assert.equal(await page.context.openRun('coordinated/quick'),true);
  slow.resolve(review('coordinated/slow','Slow'));
  assert.equal(await first,false);
  assert.equal(page.read('view.id'),'coordinated/quick');
  const screens=deferred(),late=await board(async path=>path.startsWith('/api/screens')?screens.promise:review('coordinated/quick','Quick'));
  const opening=late.context.openScreens('chromium');
  await late.context.openRun('coordinated/quick');
  screens.resolve({captures:[]});await opening;
  assert.equal(late.read('view.kind'),'run');
});

test('the capture chosen last is the one shown, whichever arrives last',async()=>{
  const answers=[],page=await board(async path=>{
    if(!path.includes('capture='))return {captures:[capture('newest','designer',[])]};
    const answer=deferred();answers.push(answer);return answer.promise;});
  await page.context.openScreens('chromium');
  const first=page.context.chooseCapture('designer','older'),second=page.context.chooseCapture('designer','oldest');
  await settle();
  answers[1].resolve({captures:[capture('oldest','designer',[])]});await second;
  answers[0].resolve({captures:[capture('older','designer',[])]});await first;
  assert.equal(page.read('SCREENS.chromium[0].id'),'oldest');
});

test('leaving a note and choosing an answer in one click keeps both',async()=>{
  const store={issues:{},links:{}},writes=[],first=deferred();
  const page=await board(async(path,body)=>{
    if(path!=='/api/answer')return review('coordinated/run','Finding');
    writes.push(body);if(writes.length===1)await first.promise;
    store.links[body.id]={issue:'designer-0001'};store.issues['designer-0001']={status:body.status,note:body.note,option:null};
    return structuredClone(store);});
  await page.context.openRun('coordinated/run');
  page.note('Move Save.');
  const noted=page.context.answer({note:'Move Save.'},true),chosen=page.context.answer({status:'approved'});
  await settle();
  assert.equal(writes.length,1,'the second write waits for the first');
  first.resolve();await Promise.all([noted,chosen]);
  assert.deepEqual(writes.map(w=>[w.status,w.note]),[['needs-fix','Move Save.'],['approved','Move Save.']]);
  assert.deepEqual(page.alerts,[]);
});

test('a write that fails says so, and the ones after it still run',async()=>{
  let refuse=true;const writes=[];
  const page=await board(async(path,body)=>{
    if(path!=='/api/answer')return review('coordinated/run','Finding');
    writes.push(body);return refuse?new Error('answers.json cannot be read'):{issues:{},links:{}};});
  await page.context.openRun('coordinated/run');
  await page.context.clear();
  assert.deepEqual(page.alerts,['Answer not cleared: answers.json cannot be read']);
  refuse=false;await page.context.answer({status:'deferred'});
  assert.deepEqual(writes.map(w=>w.clear||w.status),[true,'deferred']);
  assert.equal(page.alerts.length,1);
});

test('the review on screen stays while an answer reads it again',async()=>{
  const again=deferred();let reads=0;
  const page=await board(async path=>path==='/api/answer'?{issues:{},links:{}}:++reads===1?review('coordinated/run','Before'):again.promise);
  await page.context.openRun('coordinated/run');
  const saving=page.context.answer({status:'approved'});await settle();
  assert.equal(reads,2);
  assert.equal(page.read('items()[0].title'),'Before');
  again.resolve(review('coordinated/run','After'));await saving;
  assert.equal(page.read('items()[0].title'),'After');
});

test('a completed answer does not replace a note typed since',async()=>{
  const held=deferred(),page=await board(async path=>path==='/api/answer'?held.promise:review('coordinated/run','Finding'));
  await page.context.openRun('coordinated/run');page.context.render();
  const note=page.note(''),detail=page.element('#detail');
  const saving=page.context.answer({status:'needs-fix'});await settle();
  note.value='Still typing';detail.innerHTML='as it was';
  held.resolve({issues:{'designer-0001':{status:'needs-fix',note:''}},links:{'coordinated/run/F1':{issue:'designer-0001'}}});await saving;
  assert.equal(detail.innerHTML,'as it was');
  note.value='';await page.context.answer({status:'approved'});
  assert.notEqual(detail.innerHTML,'as it was');
});

test('searching screens redraws once typing pauses',async()=>{
  const screen=id=>({id,title:id,group:'Editing',change:'new',src:null});
  const page=await board(async()=>({captures:[capture('one','designer',[screen('first'),screen('second')])]}));
  await page.context.openScreens('chromium');
  const list=page.element('#list'),before=list.innerHTML,search=page.element('#screen-search');
  for(const value of ['s','se','sec'])search.oninput({target:{value,selectionStart:value.length}});
  assert.equal(list.innerHTML,before);
  page.pause();
  assert.match(list.innerHTML,/second/);assert.doesNotMatch(list.innerHTML,/>first/);
});

test('synchronizing does not bring back a page the person has left',async()=>{
  const exchange=deferred(),element={hidden:false,textContent:'',querySelectorAll:()=>[]},requests=[];
  const context={URLSearchParams,document:{hidden:false,activeElement:null},setInterval:()=>{},render:()=>{},
    $:selector=>selector==='#test-monitor details[open]'?null:selector==='#test-run-detail'?{textContent:''}:element,
    fetch:async()=>exchange.promise,api:async url=>{requests.push(url);return {version:'one',data:{runs:[]},warnings:[],sync:null};}};
  runInNewContext(monitor,context);context.renderTests=()=>{};
  await context.openTests();
  const syncing=context.syncTests();context.leaveTests();
  exchange.resolve({});await syncing;
  assert.equal(requests.length,1);
  assert.equal(runInNewContext('testMode',context),false);
  await context.openTests();
  assert.equal(requests.length,2,'opening Tests again reads what the exchange brought');
});

test('evidence that expires twice is reported rather than read forever',async()=>{
  let loads=0;const element={hidden:false,textContent:'',innerHTML:'',scrollTop:0,querySelectorAll:()=>[],focus:()=>{},scrollIntoView:()=>{}};
  const context={URLSearchParams,esc:String,document:{hidden:false,activeElement:null},setInterval:()=>{},$:()=>element,
    fetch:async()=>({ok:false,status:409,json:async()=>({error:'History cache changed'})}),
    api:async()=>{assert.ok(++loads<5);return {version:'v'+loads,sync:null,warnings:[],data:{categories:[],runs:[],suites:[],tests:[{
      id:'t',name:'Test',repository:'repo',suite:'Browser',failures:2,attempts:2,recovered:0,recent:[],latest:{status:'failed',at:'2026-12-01'}}]}};}};
  runInNewContext(monitor,context);
  await context.openTests();
  assert.equal(loads,2);
  assert.equal(element.textContent,'Could not read test history: History cache changed');
});

test('a run missing from the loaded records is said to be missing',async()=>{
  const detail={innerHTML:'',textContent:'',scrollIntoView:()=>{}},link={dataset:{testRun:'gone'}};
  const element={hidden:false,innerHTML:'',scrollTop:0,querySelectorAll:query=>query==='[data-test-run]'?[link]:[]};
  const context={esc:String,document:{activeElement:null},setInterval:()=>{},$:selector=>selector==='#test-run-detail'?detail:element};
  runInNewContext(monitor,context);
  runInNewContext("testMode=true;testView='history';testData={version:'one',categories:[],warnings:[],tests:[],runs:[]};",context);
  await context.renderTests();
  link.onclick();
  assert.match(detail.innerHTML,/do not include this run/);
});
test('answered decisions show their saved answer without asking again, and clearing restores the prompt',()=>{
  const context={};
  runInNewContext(page.slice(page.indexOf('const LABEL='),page.indexOf('async function api(')),context);
  runInNewContext(page.slice(page.indexOf('function chips('),page.indexOf('function list(')),context);
  const item={id:'decision/layout',selfIdentified:true,kind:'decision',status:'decision',
    options:[{key:'2',label:'Follow the tab'}],problems:['Missing local evidence']};
  assert.match(context.chips(item),/Needs your decision/);
  for(const answer of [{status:'option',option:'2'},{status:'approved'},{status:'needs-fix'},{status:'deferred'}]){
    context.saved=answer;
    runInNewContext("INDEX.answers.issues['decision/layout']=saved",context);
    const before=JSON.stringify(answer),badges=context.chips(item);
    assert.doesNotMatch(badges,/Needs your decision/);
    assert.match(badges,/You/);
    assert.match(badges,/Not ready to decide/,'evidence limitations remain visible');
    if(answer.option)assert.match(badges,/You chose: Follow the tab/);
    assert.equal(JSON.stringify(answer),before,'rendering must not change the saved answer');
  }
  runInNewContext("delete INDEX.answers.issues['decision/layout']",context);
  assert.match(context.chips(item),/Needs your decision/);
  runInNewContext("INDEX.answers.issues['decision/layout']=saved",context);
  assert.match(context.chips({...item,status:'confirmed'}),/Confirmed defect/,'reviewer verdicts are independent of answers');
});

test('attention labels distinguish historical evidence and latest passes without assuming current code fails',()=>{
  const context={$:()=>({}),setInterval:()=>{}};
  runInNewContext(monitor,context);
  const historical={latest:{status:'failed',origin:'Historical failure bundle'},failures:2};
  const failed={latest:{status:'failed',origin:'REST checks'},failures:1};
  const passing={latest:{status:'passed',origin:'Historical failure bundle'},failures:2};
  const skipped={latest:{status:'skipped'},failures:2};
  assert.equal(context.testResultLabel(historical),'Historical failure');
  assert.equal(context.testResultLabel(failed),'Failed — latest recorded');
  assert.equal(context.testResultLabel(passing),'Passing — latest recorded');
  assert.equal(context.testResultLabel(skipped),'skipped');
  assert.equal(context.testAttentionSummary([historical,failed,passing,skipped]),
    '2 tests failing in the latest run · 1 test passing now, after failing at least twice in the last 20 runs · 1 test with another latest result, after failing at least twice');
});

test('selecting a test reveals and focuses its details, while ordinary renders retain scroll',async()=>{
  let scrolled=0,focused=0,release;
  const elements=new Map(),button={dataset:{testId:'chosen'}};
  const element=selector=>{
    if(!elements.has(selector))elements.set(selector,{scrollTop:120,innerHTML:'',
      querySelectorAll:query=>query==='[data-test-id]'?[button]:[],
      focus:()=>{focused++;},scrollIntoView:()=>{scrolled++;}});
    return elements.get(selector);
  };
  const context={$:element,esc:String,setInterval:()=>{},document:{activeElement:null}};
  runInNewContext(monitor,context);
  runInNewContext(`testMode=true;testData={version:'one',categories:[],warnings:[],runs:[],tests:[{
    id:'chosen',name:'Selected test',repository:'repo',suite:'Browser',failures:2,attempts:3,recovered:0,
    latest:{status:'passed',at:'2026-11-30T12:00:00Z'},recent:[],history:[]}]};`,context);
  await context.renderTests();
  assert.equal(scrolled,0);assert.equal(focused,0);
  assert.match(element('#test-monitor').innerHTML,/Passing — latest recorded/);
  button.onclick();await Promise.resolve();
  assert.equal(scrolled,1);assert.equal(focused,1);
  await context.renderTests();assert.equal(scrolled,1);
  context.loadTestEvidence=()=>new Promise(resolve=>{release=resolve;});
  const stale=context.renderTests(true);
  runInNewContext('testMode=false;testRender++;',context);
  release({history:[]});await stale;
  assert.equal(scrolled,1,'a stale detail load must not move focus or scroll');
});

test('automatic refresh does not supersede a slow history load and preserves open evidence',async()=>{
  let release,requests=0,renders=0,timer,inspecting=false;
  const element={hidden:false,textContent:'',querySelectorAll:()=>[]};
  const context={URLSearchParams,document:{hidden:false,activeElement:null},
    $:selector=>selector==='#test-monitor details[open]'?(inspecting?{}:null):selector==='#test-run-detail'?{textContent:''}:element,
    api:()=>{requests++;return new Promise(resolve=>{release=resolve;});},
    setInterval:callback=>{timer=callback;}};
  runInNewContext(monitor,context);
  context.renderTests=()=>{renders++;};
  const load=context.openTests();
  timer();timer();
  assert.equal(requests,1,'minute ticks must not overtake the pending response');
  release({version:'first',data:{runs:['first']},warnings:[],sync:null});await load;
  assert.equal(renders,1,'the initial response must become visible');
  inspecting=true;
  const refresh=context.openTests(true,true);
  release({version:'new',data:{runs:['new']},warnings:[],sync:null});await refresh;
  assert.equal(requests,2);
  assert.equal(renders,1,'automatic refresh must keep open evidence intact');
});
test('unchanged refresh retains loaded rows and only updates synchronization status',async()=>{
  const element={hidden:false,textContent:'',querySelectorAll:()=>[]},sync={textContent:''};
  let renders=0,calls=0;
  const context={URLSearchParams,document:{hidden:false,activeElement:null},
    $:selector=>selector==='#test-sync-status'?sync:selector==='#test-monitor details[open]'?null:selector==='#test-run-detail'?{textContent:''}:element,
    setInterval:()=>{},api:async()=>++calls===1?{version:'one',data:{runs:['kept']},warnings:[],sync:null}:
      {version:'one',unchanged:true,warnings:[],sync:{lastSuccess:'2026-11-30T10:00:00Z',pending:2}}};
  runInNewContext(monitor,context);context.renderTests=()=>{renders++;};
  await context.openTests();await context.openTests(true,true);
  assert.equal(renders,1);assert.match(sync.textContent,/2 bundles awaiting upload/);
  assert.equal(runInNewContext('testData.runs[0]',context),'kept');
});
test('only Refresh records waits for an index of the evidence as it now stands',async()=>{
  const element={hidden:false,textContent:'',querySelectorAll:()=>[]},urls=[];
  const context={URLSearchParams,document:{hidden:false,activeElement:null},
    $:selector=>selector==='#test-monitor details[open]'?null:selector==='#test-run-detail'?{textContent:''}:element,
    setInterval:()=>{},fetch:async()=>({}),
    api:async url=>{urls.push(url);return {version:'one',data:{runs:[]},warnings:[],sync:null};}};
  runInNewContext(monitor,context);context.renderTests=()=>{};
  await context.openTests();await context.openTests(true,true);await context.syncTests();
  assert.deepEqual(urls.map(url=>new URLSearchParams(url.split('?')[1]).get('current')),[null,null,'1']);
});
test('detail requests are coalesced, versioned, and failures remain retryable',async()=>{
  const element={},responses=[];let calls=0;
  const context={$:()=>element,setInterval:()=>{},fetch:async url=>{
    calls++;return new Promise(resolve=>responses.push({url,resolve}));}};
  runInNewContext(monitor,context);
  const first=context.loadTestEvidence({version:'one'},{id:'test'});
  const concurrent=context.loadTestEvidence({version:'one'},{id:'test'});
  assert.equal(calls,1);
  responses[0].resolve({ok:true,json:async()=>({history:[{message:'complete'}]})});
  assert.deepEqual(await first,await concurrent);
  const next=context.loadTestEvidence({version:'two'},{id:'test'});
  assert.match(responses[1].url,/version=two/);
  responses[1].resolve({ok:false,status:409,json:async()=>({error:'expired'})});
  await assert.rejects(next,e=>e.status===409);
  const retry=context.loadTestEvidence({version:'two'},{id:'test'});
  assert.equal(calls,3);
  responses[2].resolve({ok:true,json:async()=>({history:[]})});await retry;
});
test('a slower machine response cannot replace the newly selected machine',async()=>{
  const element={hidden:false,textContent:'',querySelectorAll:()=>[]},responses=[];
  const context={URLSearchParams,document:{hidden:false,activeElement:null},
    $:selector=>selector==='#test-monitor details[open]'?null:selector==='#test-run-detail'?{textContent:''}:element,
    api:()=>new Promise(resolve=>responses.push(resolve)),setInterval:()=>{}};
  runInNewContext(monitor,context);context.renderTests=()=>{};
  runInNewContext("testMachine='old'",context);const old=context.openTests(true);
  runInNewContext("testMachine='new'",context);const newer=context.openTests(true);
  responses[1]({version:'new',data:{runs:['new']},warnings:[],sync:null});await newer;
  responses[0]({version:'old',data:{runs:['old']},warnings:[],sync:null});await old;
  assert.equal(runInNewContext('testData.runs[0]',context),'new');
});
test('queued notes retain a preceding status and do not redraw a different screen', async()=>{
  const field={value:'First note'}, status={}, writes=[];
  const state={id:'one',evidenceId:'exact-evidence',group:'Editing',required:true};
  const capture={id:'capture',screens:[state],coverageRows:[{group:'Editing'}]};
  const item={...state,capture};
  let redraws=0, release;
  const first=new Promise(resolve=>{release=resolve;});
  const context={SCREENS:{chromium:[capture]},view:{kind:'screens',profile:'chromium'},cursor:0,
    items:()=>[item],$:selector=>selector==='#screen-note'?field:status,
    list:()=>{redraws++;},detail:()=>{redraws++;},
    api:async(_,options)=>{const body=JSON.parse(options.body);writes.push(body);if(writes.length===1)await first;return {status:body.status,note:body.note};}};
  runInNewContext(saving,context);
  const bookmark=context.saveScreenNote(item,{status:'bookmark'});
  field.value='A later note';
  const note=context.saveScreenNote(item,{});
  await Promise.resolve();
  assert.equal(writes.length,1,'writes are serialized');
  context.view.profile='webkit-touch';
  release();await Promise.all([bookmark,note]);
  assert.deepEqual(writes.map(w=>[w.status,w.note]),[['bookmark','First note'],['bookmark','A later note']]);
  assert.equal(state.human.note,'A later note');
  assert.equal(state.human.status,'bookmark');
  assert.equal(redraws,0,'a completed save must not redraw a different profile');
});

test('a completed save does not replace newer unsaved text',async()=>{
  const field={value:'Saved text'},status={},state={id:'one',evidenceId:'same',group:'Editing',required:true};
  const capture={id:'capture',screens:[state],coverageRows:[]},item={...state,capture};
  let release,detailCalls=0;
  const response=new Promise(resolve=>{release=resolve;});
  const context={SCREENS:{chromium:[capture]},view:{kind:'screens',profile:'chromium'},cursor:0,items:()=>[item],
    $:selector=>selector==='#screen-note'?field:status,list:()=>{},detail:()=>{detailCalls++;},api:()=>response};
  runInNewContext(saving,context);
  const pending=context.saveScreenNote(item,{});
  field.value='Still typing';release({status:null,note:'Saved text'});await pending;
  assert.equal(detailCalls,0);assert.equal(field.value,'Still typing');assert.match(status.textContent,/not yet saved/);
});

test('server-paged test rows, run rows, and on-demand run evidence fetch only what is shown',async()=>{
  const urls=[],elements=new Map(),runButton={dataset:{testRun:'r1'}},missingButton={dataset:{testRun:'gone'}};
  const element=selector=>{
    if(!elements.has(selector))elements.set(selector,{hidden:false,innerHTML:'',textContent:'',scrollTop:0,
      querySelectorAll:query=>query==='[data-test-run]'?[runButton,missingButton]:[],
      scrollIntoView:()=>{},focus:()=>{},scrollTo:()=>{}});
    return elements.get(selector);
  };
  const row={id:'t1',name:'works',repository:'cedar-workspace',suite:'Vitest',category:'Frontend',
    failures:2,attempts:2,recovered:0,recent:[{status:'failed'}],latest:{status:'failed',at:'2026-12-01T10:00:00Z',origin:'CLI'}};
  const slimRun={id:'r1',repository:'cedar-workspace',origin:'CLI',outcome:'failed',counts:{failed:1},at:'2026-12-01T10:00:00Z',category:'Frontend'};
  const fullRun={...slimRun,diagnostic:'full run diagnostic'};
  const context={URLSearchParams,esc:String,document:{hidden:false,activeElement:null},setInterval:()=>{},$:element,
    api:async url=>{urls.push(url);return {version:'v1',sync:null,warnings:[],data:{
      categories:[{name:'Frontend',known:1,counts:{failed:1},unavailable:0,reused:0}],suites:[],machines:[],
      testCount:1,attentionCount:1,runCount:1}};},
    fetch:async url=>{
      urls.push(url);
      if(url.startsWith('/api/test-rows?'))return {ok:true,status:200,json:async()=>({total:1,page:0,pageSize:100,rows:[row],attention:{historical:0,failed:1,passing:0,other:0}})};
      if(url.startsWith('/api/test-evidence?'))return {ok:true,status:200,json:async()=>({...row,history:[{at:'2026-12-01T10:00:00Z',status:'failed',message:'boom',run:'r1'}]})};
      if(url.startsWith('/api/test-runs?'))return {ok:true,status:200,json:async()=>({runs:[slimRun]})};
      if(url.includes('id=r1'))return {ok:true,status:200,json:async()=>fullRun};
      return {ok:false,status:400,json:async()=>({error:'Unknown run: gone'})};
    }};
  runInNewContext(monitor,context);
  await context.openTests();
  assert.match(element('#test-monitor').innerHTML,/1 test failing in the latest run/);
  assert.match(element('#test-monitor').innerHTML,/works/);
  assert.ok(urls.some(u=>u.startsWith('/api/test-rows?version=v1&view=attention')));
  runButton.onclick();await settle();
  assert.match(element('#test-run-detail').innerHTML,/full run diagnostic/);
  missingButton.onclick();await settle();
  assert.match(element('#test-run-detail').innerHTML,/do not include this run/);
  runInNewContext("testView='history';",context);
  await context.renderTests();
  assert.ok(urls.some(u=>u.startsWith('/api/test-runs?version=v1')));
  assert.match(element('#test-monitor').innerHTML,/cedar-workspace/);
});

test('stale run-evidence click cannot overwrite a later click and 409 triggers refresh',async()=>{
  const first=deferred(),second=deferred(),elements=new Map();
  const btnA={dataset:{testRun:'a'}},btnB={dataset:{testRun:'b'}};
  const element=selector=>{
    if(!elements.has(selector))elements.set(selector,{hidden:false,innerHTML:'',textContent:'',scrollTop:0,
      querySelectorAll:query=>query==='[data-test-run]'?[btnA,btnB]:[],scrollIntoView:()=>{},focus:()=>{}});
    return elements.get(selector);
  };
  let historyCalls=0;
  const context={URLSearchParams,esc:String,document:{hidden:false,activeElement:null},setInterval:()=>{},$:element,
    api:async()=>{historyCalls++;return {version:'v'+historyCalls,sync:null,warnings:[],data:{categories:[],suites:[],machines:[],testCount:0,attentionCount:0,runCount:0}};},
    fetch:async url=>{
      if(url.startsWith('/api/test-runs?'))return {ok:true,status:200,json:async()=>({runs:[]})};
      if(url.includes('id=a'))return first.promise;
      if(url.includes('id=b'))return second.promise;
      return {ok:false,status:409,json:async()=>({error:'expired'})};
    }};
  runInNewContext(monitor,context);
  runInNewContext("testMode=true;testView='history';testData={version:'v1',categories:[],suites:[],machines:[],warnings:[]};",context);
  await context.renderTests();
  btnA.onclick();btnB.onclick();
  second.resolve({ok:true,status:200,json:async()=>({id:'b',repository:'repo-b',origin:'CLI',at:'2026-12-02',counts:{}})});
  await settle();
  first.resolve({ok:true,status:200,json:async()=>({id:'a',repository:'repo-a',origin:'CLI',at:'2026-12-01',counts:{}})});
  await settle();
  assert.match(element('#test-run-detail').innerHTML,/repo-b/);
  assert.doesNotMatch(element('#test-run-detail').innerHTML,/repo-a/);
});

test('duplicate run links select the same evidence from history, suites and individual tests',async()=>{
  const elements=new Map(),requests=[];
  let links=[];
  const element=selector=>{
    if(!elements.has(selector))elements.set(selector,{innerHTML:'',scrollTop:0,scrollIntoView:()=>{},
      querySelectorAll(query){
        if(query!=='[data-test-run]')return [];
        links=Array.from(this.innerHTML.matchAll(/data-test-run="([^"]+)"/g),m=>({dataset:{testRun:m[1]}}));
        return links;
      }});
    return elements.get(selector);
  };
  const common={repository:'cedar-workspace',origin:'CLI',at:'2026-11-01',category:'Frontend'};
  const runs=['failed','passed'].map((outcome,n)=>({...common,id:'same',runKey:'row:'+n,
    outcome,counts:{[outcome]:1},diagnostic:'evidence-'+outcome}));
  const data={version:'snapshot',categories:[],warnings:[],machines:[],
    suites:[{...runs[1],run:'same',name:'Browser',known:true}],
    tests:[{...common,id:'t',name:'edit',suite:'Browser',failures:1,attempts:2,recovered:0,
      latest:{...common,status:'failed'},history:runs.map(r=>({...common,run:r.id,runKey:r.runKey,status:r.outcome}))}]};
  const context={data,URLSearchParams,esc:String,document:{activeElement:null},setInterval:()=>{},$:element,
    fetch:async url=>{
      const {pathname,searchParams:q}=new URL(url,'http://board');
      assert.equal(q.get('version'),'snapshot');
      if(pathname==='/api/test-runs'){
        assert.equal(q.get('category'),'Frontend');
        const rows=runs.filter(r=>r.outcome.includes(q.get('q'))).map(({id,runKey,diagnostic,...r})=>({...r,id:runKey,runId:id}));
        return {ok:true,json:async()=>({runs:rows})};
      }
      assert.equal(pathname,'/api/test-run');
      requests.push(q.get('id'));
      return {ok:true,json:async()=>runs.find(r=>r.runKey===q.get('id'))};
    }};
  runInNewContext(monitor,context);
  runInNewContext("testMode=true;testData=data;testView='history';testCategory='Frontend';",context);
  async function check(...outcomes){
    await context.renderTests();
    assert.equal(links.length,outcomes.length);
    for(const [i,outcome] of outcomes.entries()){
      links[i].onclick();
      await settle();
      assert.match(element('#test-run-detail').innerHTML,new RegExp('evidence-'+outcome));
    }
  }
  await check('failed','passed');
  runInNewContext("testSearch='passed';",context);
  await check('passed');
  runInNewContext("testSearch='';testView='suites';",context);
  await check('passed');
  runInNewContext("testView='all';",context);
  await check('failed','passed');
  assert.deepEqual(requests,['row:0','row:1'],'cache each row independently within the snapshot');
  data.runs=runs;
  runInNewContext("testView='history';",context);
  await check('failed','passed');
});
