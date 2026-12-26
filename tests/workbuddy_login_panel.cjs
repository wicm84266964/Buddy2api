// Exercise the panel's actual login handlers with Vue refs and a fake clock.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const web = name => fs.readFileSync(path.join(__dirname, '..', 'web', name), 'utf8');
const page = web('index.html');
const script = page.slice(page.lastIndexOf('<script>') + 8, page.lastIndexOf('</script>'));
new vm.Script(script);
const handlers = script.slice(script.indexOf('  function stopLoginPoll()'), script.indexOf('  async function keepaliveAll()'));
const sandbox = vm.createContext({});
vm.runInContext(web('vendor/vue.global.prod.min.js'), sandbox);
const {ref} = sandbox.Vue;
let timer, polls = 0, reloads = 0, resolvePoll;
const ctx = {
  login:ref(null), loginHidden:ref(false), loginBusy:ref(false), loginRealm:ref('cn'),
  discChannel:ref('workbuddy'), loginTimer:null, loginPopup:null, p:{token:'',toast(){}},
  window:{open:()=>({close(){this.closed=true;}})}, load:async()=>{reloads++;},
  setTimeout(fn,ms){assert.equal(ms,3000);assert.ok(!timer);timer=fn;return 1;},
  clearTimeout(){timer=null;},
  async fetch(url,options){
    if(options.method==='POST')return {ok:true,json:async()=>({url:'https://example.test',state:'test'})};
    polls++;
    return new Promise(resolve=>{resolvePoll=result=>resolve({ok:true,json:async()=>result});});
  }
};
vm.runInNewContext(handlers,ctx);
const turn = () => new Promise(resolve=>setImmediate(resolve));
(async()=>{
  ctx.openLogin();
  const start=ctx.startLogin();
  ctx.closeLogin();
  await start;
  assert.equal(ctx.loginHidden.value,true);
  assert.equal(polls,1);
  assert.ok(!timer);
  resolvePoll({done:false});
  await turn();
  ctx.openLogin();
  assert.equal(ctx.login.value.phase,'waiting');
  ctx.closeLogin();
  const tick=timer;timer=null;
  const pending=tick();
  assert.equal(polls,2);
  assert.ok(!timer);
  resolvePoll({done:true,updated:true});
  await pending;
  assert.equal(reloads,1);
  assert.equal(ctx.login.value,null);
  assert.ok(!timer);
  ctx.openLogin();await ctx.startLogin();
  ctx.cancelLogin();
  resolvePoll({done:true});
  await turn();
  assert.equal(reloads,1);
  assert.ok(!timer);
  ctx.openLogin();await ctx.startLogin();
  resolvePoll({done:true,updated:true});
  await turn();
  assert.equal(ctx.login.value.phase,'done');
  assert.equal(reloads,2);
  ctx.closeLogin();
  assert.equal(ctx.login.value,null);
})().catch(err=>{console.error(err);process.exitCode=1;});
