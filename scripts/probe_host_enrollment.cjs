// Settings -> signed Servitor Backup -> Saturn on the disposable host.
const fs=require('node:fs'),path=require('node:path'),assert=require('node:assert/strict');
const {execFileSync}=require('node:child_process');
const root=path.resolve(__dirname,'..'),origin='https://mastermind.qualification.test';
const {chromium}=require(path.join(root,'scripts/lib/browser.cjs'));
const enrollmentRoute='/api/owner/agents/neptune/enroll';
const statusRoute='/api/owner/agents/neptune/initialization';
const profiles={
  'archive-only':['archive'],
  'mirror-reader':['mirror','reader'],
  paired:['archive','mirror','reader'],
};
const requestedProfile=process.argv.find(value=>value.startsWith('--profile='))?.slice('--profile='.length);
const profile=requestedProfile??'paired';
const review=process.argv.includes('--review');

(async()=>{
  assert.ok(Object.hasOwn(profiles,profile),'Choose archive-only, mirror-reader or paired');
  const clean=process.argv.includes('--clean-host'),host=clean?'mastermind-clean-install-host':'mastermind-qualification-host',port=clean?18446:18445;
  const project=clean?'mastermind-clean-install':'mastermind-host-qualification';
  const identity=execFileSync('docker',['inspect','--format',
    '{{.Config.Hostname}} {{index .Config.Labels "com.docker.compose.project"}}',host],{encoding:'utf8'});
  assert.equal(identity.trim(),'mastermind-qualification-host '+project,'Use the disposable Compose host');
  const key=execFileSync('docker',['exec',host,'cat','/opt/exocortex/mastermind/secrets/core/bootstrap_access_key'],{encoding:'utf8'}).trim();
  const browser=await chromium.launch({headless:true,args:['--host-resolver-rules=MAP mastermind.qualification.test 127.0.0.1:'+port]});
  try{
    const context=await browser.newContext({ignoreHTTPSErrors:true,viewport:{width:1920,height:1080}});
    const page=await context.newPage();
    await page.goto(origin+'/settings');
    await page.getByLabel('Access Key',{exact:true}).fill(key);
    const [login]=await Promise.all([
      page.waitForResponse(response=>new URL(response.url()).pathname==='/api/auth/login'&&response.request().method()==='POST'),
      page.getByRole('button',{name:'Enter service',exact:true}).click(),
    ]);
    assert.equal(login.status(),200,'Owner settings login failed');
    await page.getByRole('heading',{name:'settings',exact:true}).waitFor();
    let requestId;
    if(!review){
      const file=path.join(root,clean?'.local/clean-install/enrollment.json':'.local/host-fixture/enrollment.json');
      const {code}=JSON.parse(fs.readFileSync(file,'utf8'));
      assert.ok(typeof code==='string'&&/^[A-Za-z0-9_-]{32}$/.test(code),'The lab fixture needs a fresh setup code');
      await page.locator('[data-agent-init]').click();
      await page.getByRole('heading',{name:'Initialize Servitor Backup',exact:true}).waitFor();
      await page.getByLabel('One-time setup code',{exact:true}).fill(code);
      const [response]=await Promise.all([
        page.waitForResponse(item=>new URL(item.url()).pathname===enrollmentRoute && item.request().method()==='POST'),
        page.getByRole('button',{name:'Initialize',exact:true}).click(),
      ]);
      assert.equal(response.status(),200,'The host did not accept the typed enrollment');
      requestId=(await response.json()).request_id;
      assert.match(requestId,/^(?:[a-f0-9]{32}|[a-f0-9-]{36})$/);
    }
    let previous, result;
    for(let tick=0;tick<600;tick++){
      await page.waitForTimeout(1000);
      result=await page.evaluate(async route=>{
        const r=await fetch(route);
        return r.ok?await r.json():{state:'RECONNECTING',http:r.status};
      },statusRoute).catch(()=>({state:'RECONNECTING'}));
      if(result.http===401){
        const login=await page.evaluate(async access_key=>(await fetch('/api/auth/login',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({access_key})})).status,key);
        assert.equal(login,200,'Owner session reconnection failed');
      }
      if(result.state!==previous){
        console.log(JSON.stringify({utc:new Date().toISOString(),state:result.state}));
        previous=result.state;
      }
      if((!requestId||result.request_id===requestId)&&['COMPLETED','FAILED'].includes(result.state))break;
    }
    const suffix=(requestedProfile?'.'+profile:'')+(clean?'.clean':'')+(review?'.review':'');
    const evidence={profile,state:result.state,request_id:result.request_id,job_id:result.job_id,capabilities:result.capabilities};
    fs.mkdirSync(path.join(root,'artifacts'),{recursive:true});
    fs.writeFileSync(path.join(root,'artifacts/host-enrollment'+suffix+'.json'),JSON.stringify(evidence,null,2));
    if(requestId)assert.equal(result.request_id,requestId,'Expected the enrollment submitted by this run');
    assert.equal(result.state,'COMPLETED','Signed enrollment did not complete');
    assert.deepEqual(result.capabilities,profiles[profile]);
    if(!review)await page.getByText('Connection and required functions verified.',{exact:true}).waitFor();
    await page.goto(origin+'/settings');
    await page.screenshot({path:path.join(root,'artifacts/host-enrollment'+suffix+'.png')});
    console.log('PASS Servitor Backup enrollment '+profile);
  }finally{await browser.close();}
})().catch(error=>{console.error(String(error.message).split('\n')[0]);process.exitCode=1;});
