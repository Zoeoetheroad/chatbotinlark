// node bridge/test_panel_session.js [--live]   (live mode only uses GET)
const fs=require('fs'),vm=require('vm'),assert=require('node:assert/strict');
const panel=fs.readFileSync(__dirname+'/panel.html','utf8');
const code=panel.slice(panel.indexOf('let sessionToken='),panel.indexOf('const fmtTime='));
function client(fetch){
  return vm.runInNewContext(code+'\napi',{token:'expired',signature:'old',fetch});
}
async function test(){
  let renewals=0,writes=0,reads=0;
  const fresh='a'.repeat(43);
  const api=client(async (url,opts)=>{
    if(url==='/panel'){
      renewals++;
      return {ok:true,text:async()=>panel.replace('__TOKEN__',JSON.stringify(fresh))};
    }
    if(opts.method==='POST')writes++;else reads++;
    const ok=opts.headers['X-Panel-Token']===fresh;
    return {ok,status:ok?200:403,json:async()=>ok?{ok}:{error:'unauthorized'}};
  });
  await Promise.all([assert.rejects(api('pause',{}),/重新提交/),api('state'),api('records')]);
  assert.equal(writes,1);assert.equal(reads,4);assert.equal(renewals,1);
  assert.equal((await api('state')).ok,true);
  assert.equal(renewals,1);
  if(process.argv.includes('--live')){
    for(const port of [18746,18747]){
      let statuses=[];
      const live=client(async (path,options)=>{
        assert.notEqual(options.method,'POST');
        const response=await fetch('http://127.0.0.1:'+port+path,options);
        statuses.push(response.status);
        return response;
      });
      await live('records?kind=jobs&page=1&page_size=1');
      await live('state');
      assert.deepEqual(statuses,[403,200,200,200]);
      console.log(port,statuses);
    }
  }
}
test().catch(e=>{console.error(e.message);process.exitCode=1});
