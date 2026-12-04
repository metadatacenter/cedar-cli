import {test} from 'node:test';
import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import {runInNewContext} from 'node:vm';

const page=readFileSync(new URL('../assets/ui-review-board/index.html',import.meta.url),'utf8');
const saving=page.slice(page.indexOf('let screenNoteWrites='),page.indexOf('function render()'));
const monitor=readFileSync(new URL('../assets/ui-review-board/test-monitor.js',import.meta.url),'utf8');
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

test('compact history restores complete evidence including retries and source identity',()=>{
  const element={};
  const context={$:()=>element,setInterval:()=>{}};
  runInNewContext(monitor,context);
  const source={revision:'exact'},machine={id:'one',label:'Laptop'};
  const values=['test','Browser','failure details',source,machine,'failed','passed'];
  const schemas=[['name','suite','message','source','machine','status','attemptRecords'],['name','suite','message','status','retry']];
  const observation=[0,[0,1,2,3,4,5,[[1,[0,1,2,5,0]],[1,[0,1,2,6,1]]]]];
  const result=context.unpackTests({encoding:'cedar-test-inventory-v1',values,schemas,inventory:{
    runs:[{source:3,machine:4,diagnostic:2}],suites:[{name:1,machine:4}],
    tests:[{name:0,suite:1,latest:0,history:[observation]}]}});
  const t=result.tests[0];
  assert.equal(t.latest,t.history[0]);assert.equal(t.name,'test');
  assert.equal(t.latest.source,source);assert.equal(t.latest.machine,machine);
  assert.equal(t.latest.message,'failure details');
  assert.deepEqual(t.latest.attemptRecords.map(a=>[a.status,a.message]),[['failed','failure details'],['passed','failure details']]);
  assert.equal(result.runs[0].diagnostic,'failure details');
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
