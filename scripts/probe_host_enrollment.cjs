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
const disconnect=process.argv.includes('--disconnect-after');

(async()=>{
  assert.ok(Object.hasOwn(profiles,profile),'Choose archive-only, mirror-reader or paired');
  assert.ok(!disconnect||review,'Review the exact linked job before disconnecting the fixture');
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
    const signIn=page.getByLabel('Access Key',{exact:true});
    const settings=page.getByRole('heading',{name:'settings',exact:true});
    const dialog=page.getByRole('dialog',{name:'Initialize Servitor Backup',exact:true});
    const reconnect=page.getByRole('button',{name:'Reconnect',exact:true});
    const temporary=new Set([502,503,504]);
    async function openSettings(){
      const deadline=Date.now()+120000;
      while(Date.now()<deadline){
        const response=await page.goto(origin+'/settings');
        const http=response.status();
        if(temporary.has(http)){
          console.log(JSON.stringify({event:'SETTINGS_RECONNECTING',http}));
          await page.waitForTimeout(1500);
          continue;
        }
        assert.equal(http,200,'Owner Settings HTML did not load');
        await signIn.or(settings).or(reconnect).waitFor();
        if(await reconnect.isVisible()){
          await page.waitForTimeout(1500);
          continue;
        }
        if(await signIn.isVisible()){
          await signIn.fill(key);
          const [login]=await Promise.all([
            page.waitForResponse(item=>new URL(item.url()).pathname==='/api/auth/login'&&item.request().method()==='POST'),
            page.getByRole('button',{name:'Enter service',exact:true}).click(),
          ]);
          const status=login.status();
          if(status===429 || temporary.has(status)){
            console.log(JSON.stringify({event:'OWNER_LOGIN_RECONNECTING',http:status}));
            // Respect the normal owner-login window on the shared fixture IP.
            const delay=status===429?61000:1500;
            if(Date.now()+delay>=deadline)break;
            await page.waitForTimeout(delay);
            continue;
          }
          assert.equal(status,200,'Owner settings login failed');
          await signIn.waitFor({state:'hidden'});
        }
        await settings.waitFor();
        return;
      }
      throw Error('Owner Settings did not return after the signed host restarted');
    }
    await openSettings();
    let requestId;
    if(!review){
      const file=path.join(root,clean?'.local/clean-install/enrollment.json':'.local/host-fixture/enrollment.json');
      const {code}=JSON.parse(fs.readFileSync(file,'utf8'));
      assert.ok(typeof code==='string'&&/^[A-Za-z0-9_-]{32}$/.test(code),'The lab fixture needs a fresh setup code');
      await page.locator('[data-agent-init]').click();
      await dialog.locator('button[type=submit]:enabled').waitFor();
      await dialog.getByLabel('One-time setup code',{exact:true}).fill(code);
      const submit=dialog.getByRole('button',{name:/^(Initialize|Repair connection)$/});
      const [response]=await Promise.all([
        page.waitForResponse(item=>new URL(item.url()).pathname===enrollmentRoute && item.request().method()==='POST'),
        submit.click(),
      ]);
      assert.equal(response.status(),200,'The host did not accept the typed enrollment');
      requestId=(await response.json()).request_id;
      assert.match(requestId,/^(?:[a-f0-9]{32}|[a-f0-9-]{36})$/);
    }
    let previous, result;
    const deadline=Date.now()+(review?30000:420000);
    while(Date.now()<deadline){
      await page.waitForTimeout(1000);
      result=await page.evaluate(async route=>{
        const r=await fetch(route);
        return r.ok?await r.json():{state:'RECONNECTING',http:r.status};
      },statusRoute).catch(()=>({state:'RECONNECTING'}));
      if(result.http===401)await openSettings();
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
    // Servitor may restart Core while accepting this action and invalidate
    // the original browser session. The owner reviews the same durable job.
    assert.match(result.job_id,/^[A-Za-z0-9_-]{1,128}$/);
    await openSettings();
    const recorded=page.locator('[data-agents] p').filter({hasText:'Initialization: COMPLETED · '+result.job_id});
    await recorded.getByRole('button',{name:'Review initialization',exact:true}).click();
    await dialog.getByText('Connection and required functions verified.',{exact:true}).waitFor();
    await page.screenshot({path:path.join(root,'artifacts/host-enrollment'+suffix+'.png')});
    if(disconnect){
      await dialog.getByRole('button',{name:'Close',exact:true}).click();
      await page.getByRole('button',{name:'Disconnect backup worker',exact:true}).click();
      const [accepted]=await Promise.all([
        page.waitForResponse(item=>new URL(item.url()).pathname==='/api/owner/agents/neptune/unlink' && item.request().method()==='POST'),
        page.getByRole('button',{name:'Unlink agent',exact:true}).click(),
      ]);
      assert.equal(accepted.status(),200,'Signed Backup did not accept the scoped disconnect');
      const job=(await accepted.json()).id;
      assert.match(job,/^neptune-unlink-[0-9]+-[a-f0-9]+$/);
      await page.getByText('Backup worker disconnected from Mastermind. Automatic backups are off.',{exact:true})
        .waitFor({timeout:90000});
      evidence.disconnect_job=job;
      fs.writeFileSync(path.join(root,'artifacts/host-enrollment'+suffix+'.json'),JSON.stringify(evidence,null,2));
    }
    console.log('PASS Servitor Backup enrollment '+profile);
  }finally{await browser.close();}
})().catch(error=>{console.error(String(error.message).split('\n')[0]);process.exitCode=1;});
