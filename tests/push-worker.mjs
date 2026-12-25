import test from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { webcrypto } from "node:crypto";
import vm from "node:vm";

function device(windows, fail = false) {
  const handlers = {}, receipts = [], visible = [];
  const self = {
    addEventListener: (kind, cb) => handlers[kind] = cb,
    clients: {matchAll: async options => {
      assert.equal(options.type,"window");
      assert.ok(options.includeUncontrolled);
      return windows;
    }},
    registration: {
      showNotification: async (title, data) => {
        if (fail) throw new Error("denied");
        visible.push({title,...data});
      },
      getNotifications: async ({tag}) => visible.filter(n=>n.tag===tag),
      pushManager: {getSubscription: async ()=>({endpoint:"https://companion.invalid/sample"})}
    }
  };
  const caches = {open:async()=>({put:async (_, response)=>receipts.push(await response.json())})};
  vm.runInNewContext(readFileSync("ui/sw.js","utf8"),{self,caches,crypto:webcrypto,TextEncoder,Response});
  return {receipts,visible,trigger:()=>{
    let promise;
    handlers.push({waitUntil:p=>promise=p,data:"private message"});
    return promise;
  }};
}
test("local receipt after notification, including whether any client was open",async()=>{
  for (const windows of [[],[{}]]) {
    const d=device(windows);
    await d.trigger();
    assert.equal(d.receipts.length,1);
    assert.equal(d.receipts[0].closed,windows.length===0);
    assert.equal(d.receipts[0].listed,true);
    assert.equal(d.receipts[0].at,d.visible[0].data.at);
    assert.doesNotMatch(JSON.stringify(d),/private message|companion\.invalid/);
  }
});
test("failed notification does not create a receipt",async()=>{
  const d=device([],true);
  await assert.rejects(d.trigger(),/denied/);
  assert.equal(d.receipts.length,0);
});
