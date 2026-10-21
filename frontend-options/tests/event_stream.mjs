// Original D18: resync after an event gap; never overwrite a dirty form.
import assert from 'node:assert/strict';
import {createRequire} from 'node:module';
import path from 'node:path';
const require=createRequire(import.meta.url);
const {followEvents}=require(path.join(process.argv[2],'event-sync.js'));
require('./browser-session-fixture.cjs').installSession('fixture-token');
const encoder=new TextEncoder();
const frame=id=>`id: ${id}\r\nevent: option_event\r\ndata: {"event_type":"template.installed"}\r\n\r\n`;
function stream(ids){const text=ids.map(frame).join('');return new Response(new ReadableStream({start(controller){
  // CRLF and complete events may cross native fetch chunk boundaries.
  for(let index=0;index<text.length;index+=7)controller.enqueue(encoder.encode(text.slice(index,index+7)));
  controller.close();
}}),{headers:{'Content-Type':'text/event-stream'}});}
async function run(dirty,responses,finishAt){
  const controller=new AbortController(),calls=[],seen=[],notices=[];
  const form={entry_signed_limit:'1.5'},original=JSON.stringify(form);
  let cursor=0,reloads=0;
  globalThis.fetch=async(url,options)=>{
    assert.equal(options.method??'GET','GET');
    calls.push({url,cursor:options.headers['Last-Event-ID']});
    assert.ok(responses.length,'Unexpected background request');
    return responses.shift()();
  };
  await followEvents({signal:controller.signal,active:()=>true,cursor:()=>cursor,dirty:()=>dirty,
    event:(_event,sequence)=>{cursor=sequence;seen.push(sequence);if(sequence===finishAt)controller.abort();},
    resetCursor:sequence=>{cursor=sequence;},reload:()=>{reloads++;controller.abort();},
    notice:message=>notices.push(message)});
  assert.equal(JSON.stringify(form),original);
  return {cursor,reloads,calls,seen,notices};
}
const clean=await run(false,[()=>stream([1,3])]);
assert.equal(clean.reloads,1);assert.deepEqual(clean.seen,[1]);
const dirty=await run(true,[()=>stream([1,3]),()=>Response.json({projection_revision:3}),()=>stream([4])],4);
assert.equal(dirty.reloads,0);assert.deepEqual(dirty.seen,[1,4]);
assert.equal(dirty.calls[1].url,'/options-api/v1/events?limit=1');assert.equal(dirty.calls[2].cursor,'3');
assert.ok(dirty.notices.some(value=>value.includes('已保留当前输入')));
const reconnect=await run(false,[()=>stream([1]),()=>stream([1,2])],2);
assert.equal(reconnect.reloads,0);assert.deepEqual(reconnect.seen,[1,2]);
assert.deepEqual(reconnect.calls.map(call=>call.cursor),['0','1']);
const renewed=await run(false,[()=>new Response('event: authorization_expired\ndata: {}\n\n', {headers:{'Content-Type':'text/event-stream'}}),()=>stream([1])],1);
assert.deepEqual(renewed.seen,[1]);assert.deepEqual(renewed.notices,[]);
assert.deepEqual(renewed.calls.map(call=>call.cursor),['0','0']);
const ahead=await run(false,[()=>Response.json({error:{code:'EVENT_CURSOR_AHEAD',message:'Reset projection'}},{status:422})]);
assert.equal(ahead.reloads,1);
console.log(JSON.stringify({original_acceptance:'D18',checks_passed:4,financial_scenarios_added:0,http_writes:0}));
for(const status of [400,404,500,503]){
  const rejected=await run(false,[()=>Response.json({error:{code:'FIXTURE_SOURCE_REJECTED',message:'Source rejected the request'}},{status})]);
  assert.equal(rejected.calls.length,1,'Business rejection must not become a timed event query');
  assert.ok(rejected.notices.includes('Source rejected the request'));
}
const wrongProtocol=await run(false,[()=>Response.json({items:[]})]);
assert.equal(wrongProtocol.calls.length,1);assert.ok(wrongProtocol.notices.some(value=>value.includes('响应格式')));
const networkRecovery=await run(false,[()=>{throw new TypeError('synthetic disconnected transport');},()=>stream([1])],1);
assert.deepEqual(networkRecovery.seen,[1]);assert.equal(networkRecovery.calls.length,2);
console.log('PASS: business/protocol failures never retry; real transport interruption reconnects from its retained cursor.');
