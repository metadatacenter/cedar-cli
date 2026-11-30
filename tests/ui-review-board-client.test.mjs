import {test} from 'node:test';
import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import {runInNewContext} from 'node:vm';

const page=readFileSync(new URL('../assets/ui-review-board/index.html',import.meta.url),'utf8');
const saving=page.slice(page.indexOf('let screenNoteWrites='),page.indexOf('function render()'));
const monitor=readFileSync(new URL('../assets/ui-review-board/test-monitor.js',import.meta.url),'utf8');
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
  const context={document:{hidden:false,activeElement:null},
    $:selector=>selector==='#test-monitor details[open]'?(inspecting?{}:null):selector==='#test-run-detail'?{textContent:''}:element,
    api:()=>{requests++;return new Promise(resolve=>{release=resolve;});},
    setInterval:callback=>{timer=callback;}};
  runInNewContext(monitor,context);
  context.renderTests=()=>{renders++;};
  const load=context.openTests();
  timer();timer();
  assert.equal(requests,1,'minute ticks must not overtake the pending response');
  release({runs:['first']});await load;
  assert.equal(renders,1,'the initial response must become visible');
  inspecting=true;
  const refresh=context.openTests(true,true);
  release({runs:['new']});await refresh;
  assert.equal(requests,2);
  assert.equal(renders,1,'automatic refresh must keep open evidence intact');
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
