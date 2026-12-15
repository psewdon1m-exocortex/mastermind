// Real canonical HTTPS -> own Updater -> signed immutable three-image apply.
const fs=require('node:fs'),path=require('node:path'),assert=require('node:assert/strict');
const {execFile,execFileSync}=require('node:child_process');
const {createHash}=require('node:crypto');
const {pipeline}=require('node:stream/promises');
const {chromium}=require('./lib/browser.cjs');
const root=path.resolve(__dirname,'..'),origin='https://mastermind.qualification.test';
const host='mastermind-qualification-host';
const version=process.argv[2]||'0.0.2';assert.match(version,/^\d+\.\d+\.\d+$/);
const manual=process.argv.includes('--manual-rollback');
const review=process.argv.includes('--review');
const recovery=process.argv.includes('--recover-saved-copy');
const expectedPhase=(recovery || process.argv.includes('--expect-rollback'))?'ROLLED_BACK':'COMPLETED';
assert.ok(!(review && recovery),'Recovery requires a new update run with its own saved copy');
const outfile=path.join(root,'artifacts/host-'+(manual?'manual-rollback-':'update-')+version+(review?'.review':'')+'.json');

async function saveBackup(page, record) {
  assert.match(record.request_id,/^[a-f0-9]{32}$/);
  assert.match(record.sha256,/^[a-f0-9]{64}$/);
  assert.ok(Number.isSafeInteger(record.size) && record.size > 0);
  const route='/api/owner/updates/'+record.request_id+'/backup';
  const [download]=await Promise.all([
    page.waitForEvent('download',{timeout:30000}),
    page.evaluate(url=>{
      const link=document.createElement('a');
      link.href=url;
      link.download='mastermind-backup.zip';
      document.body.appendChild(link);
      link.click();
      link.remove();
    },route),
  ]);
  // Playwright owns the operator's copy in its unpublished qualification profile.
  const file=await download.path();
  assert.equal(await download.failure(),null);
  const hash=createHash('sha256');
  for await (const block of fs.createReadStream(file)) hash.update(block);
  assert.equal(fs.statSync(file).size,record.size);
  assert.equal(hash.digest('hex'),record.sha256);
  return {file,requestId:record.request_id,size:record.size,sha256:record.sha256};
}

async function offerRecoveryCopy(page, csrf, backup) {
  const picker=page.locator('#mastermind-qualification-recovery-file');
  await page.evaluate(()=>{
    const input=document.createElement('input');
    input.type='file';
    input.id='mastermind-qualification-recovery-file';
    input.hidden=true;
    document.body.append(input);
  });
  try {
    await picker.setInputFiles(backup.file);
    return await page.evaluate(async({requestId,sha256,csrf})=>{
      const response=await fetch('/api/owner/updates/'+requestId+'/saved-backup',{
        method:'PUT',body:document.querySelector('#mastermind-qualification-recovery-file').files[0],
        headers:{'X-CSRF-Token':csrf,'Content-Type':'application/zip','X-Update-Saved':'1','X-Content-SHA256':sha256},
      });
      const result=await response.json();
      return {...result,http:response.status};
    },{requestId:backup.requestId,sha256:backup.sha256,csrf});
  } finally {
    await picker.evaluate(input=>input.remove());
  }
}

function offlineRecovery(backup) {
  const journal = path.join(root, 'artifacts/hosted-bootstrap/fault-systemd.log');
  if (!fs.existsSync(journal) || fs.statSync(journal).size > 65536) return;
  return fs.readFileSync(journal, 'utf8').split('\n')
    .filter(line => line.startsWith('{') && line.endsWith('}'))
    .map(line => JSON.parse(line))
    .find(row => row.request_id === backup.requestId && row.recovery_pending === true && row.migration_stopped === true);
}

async function offerHostRecoveryCopy(job, backup) {
  assert.match(job.job_id, /^spool-[a-f0-9]+$/);
  const args = ['exec', '-i', host, 'mastermind-install', 'recover',
    '--job', job.job_id, '--archive-size', String(backup.size), '--confirm-saved'];
  let child;
  const answer = new Promise((resolve, reject) => {
    child = execFile('docker', args, { timeout: 210000, maxBuffer: 65536 }, (error, stdout, stderr) => {
      if (error) reject(new Error(stderr.trim() || 'Offline recovery command failed'));
      else resolve(stdout);
    });
  });
  // An early command rejection also closes its input. Keep the command's diagnostic.
  const transfer = pipeline(fs.createReadStream(backup.file), child.stdin).catch(error => error);
  const [stdout, transferError] = await Promise.all([answer, transfer]);
  if (transferError) throw transferError;
  const accepted = JSON.parse(stdout);
  assert.deepEqual(accepted, { job_id: job.job_id, request_id: backup.requestId, state: 'ROLLING_BACK', sha256: backup.sha256 });
}

(async()=>{
  const identity=execFileSync('docker',['inspect','--format','{{.Config.Hostname}} {{index .Config.Labels "com.docker.compose.project"}}',host],{encoding:'utf8'});
  assert.equal(identity.trim(),host+' mastermind-host-qualification','The probe requires the disposable Compose host');
  const key=execFileSync('docker',['exec',host,'cat','/opt/exocortex/mastermind/secrets/core/bootstrap_access_key'],{encoding:'utf8'}).trim();
  const browser=await chromium.launch({headless:true,args:['--host-resolver-rules=MAP mastermind.qualification.test 127.0.0.1:18445']});
  const started=Date.now(),events=[];
  try{
    const context=await browser.newContext({ignoreHTTPSErrors:true,acceptDownloads:true,viewport:{width:1600,height:1000}});
    const page=await context.newPage();await page.goto(origin+'/settings');
    async function login(){
      const deadline=Date.now()+95000;
      for(;;){
        const result=await page.evaluate(async key=>{
          const response=await fetch('/api/auth/login',{method:'POST',
            headers:{'Content-Type':'application/json'},body:JSON.stringify({access_key:key})});
          return {status:response.status,csrf:response.ok?(await response.json()).csrf:undefined};
        },key);
        if(result.status===200){
          assert.equal(typeof result.csrf,'string','Owner login returned no CSRF token');
          return result.csrf;
        }
        // The other signed-host probes share this disposable owner's rate window.
        const delay=result.status===429?61000:1500;
        if(![429,502,503,504].includes(result.status)||Date.now()+delay>=deadline)
          throw Error('Owner login returned HTTP '+result.status);
        console.log(JSON.stringify({event:'UPDATE_OWNER_RECONNECTING',http:result.status}));
        await page.waitForTimeout(delay);
      }
    }
    let csrf=await login();
    async function api(route,method='GET',data){return page.evaluate(async({route,method,data,csrf})=>{
      const r=await fetch(route,{method,headers:{'Content-Type':'application/json','X-CSRF-Token':csrf},body:data?JSON.stringify(data):undefined});
      let result;try{result=await r.json();}catch{result={};}return {http:r.status,...result};
    },{route,method,data,csrf});}
    const note='Qualification note '+Date.now()+'.md';
    const body='Data saved before changing the Mastermind release.\n';
    const faultNote='/api/note?path='+encodeURIComponent('Qualification rejected candidate.md');
    let preservation,requestId,previousVersion;
    if(!review){
      const installed=await api('/api/owner/agents');
      assert.equal(installed.http,200,JSON.stringify(installed));
      assert.match(installed.version,/^\d+\.\d+\.\d+$/);
      previousVersion=installed.version;
      let target;
      if(manual){
        const options=await api('/api/owner/updates/rollback');assert.equal(options.available,true,JSON.stringify(options));
        assert.equal(options.version,version);assert.equal(options.preserves_current_data,true);
        target={job_id:options.job_id};
      }else{
        const discovery=await api('/api/owner/updates/check','POST',{});
        assert.equal(discovery.http,200,JSON.stringify(discovery));assert.equal(discovery.compatible,true);
        target={version};
      }
      if (recovery) assert.equal((await api(faultNote)).http,404,'The fixture starts with a clean Vault');
      const created=await api('/api/notes','POST',{path:note,text:body});
      assert.equal(created.http,200,JSON.stringify(created));
      preservation={path:note,text:body,job_id:target.job_id};
      const accepted=await api('/api/owner/updates'+(manual?'/rollback':''),'POST',target);
      assert.equal(accepted.http,200,JSON.stringify(accepted));
      assert.match(accepted.request_id,/^[a-f0-9]{32}$/);
      requestId=accepted.request_id;
    }
    let previous='',state,backup,offeredRecovery=false;
    for(let tick=0;tick<1200;tick++){
      await page.waitForTimeout(1000);
      try{
        state=await api('/api/owner/updates');
        if(state.http===401){csrf=await login();state=await api('/api/owner/updates');}
      }catch{state={phase:'RECONNECTING'};}
      const phase=state.phase||'RECONNECTING';
      if(phase!==previous){const event={utc:new Date().toISOString(),phase,error:state.error};events.push(event);console.log(JSON.stringify(event));previous=phase;}
      if (!requestId && state.request_id && review) requestId=state.request_id;
      if (state.request_id && requestId) assert.equal(state.request_id,requestId,'Unexpected update for the fixture head');
      if (!review && phase==='WAITING_SAVED' && !state.download_consumed && !backup) {
        backup=await saveBackup(page,state);
        events.push({phase:'OPERATOR_COPY_VERIFIED',request_id:requestId,size:backup.size,sha256:backup.sha256});
      }
      if (recovery && !offeredRecovery && state.error==='UPDATE_RECOVERY_REQUIRED' && ['FAILED','ROLLBACK_FAILED'].includes(state.job_state)) {
        assert.ok(backup,'Recovery requires this run’s original ZIP');
        const accepted=await offerRecoveryCopy(page,csrf,backup);
        assert.equal(accepted.http,200,JSON.stringify(accepted));
        offeredRecovery=true;
        events.push({phase:'ORIGINAL_COPY_RETURNED',request_id:requestId,sha256:backup.sha256,transport:'https'});
        continue;
      }
      if (recovery && !offeredRecovery && backup && phase === 'RECONNECTING') {
        const job = offlineRecovery(backup);
        if (job) {
          await offerHostRecoveryCopy(job, backup);
          offeredRecovery = true;
          events.push({phase:'ORIGINAL_COPY_RETURNED',request_id:requestId,sha256:backup.sha256,transport:'servitor-host'});
          continue;
        }
      }
      if(['COMPLETED','FAILED','ROLLED_BACK'].includes(phase))break;
    }
    fs.writeFileSync(outfile,JSON.stringify({state,elapsed_ms:Date.now()-started,events,preservation,previous_version:previousVersion},null,2));
    if (!review) assert.ok(backup,'No verified operator ZIP was saved');
    if (recovery) assert.ok(offeredRecovery,'The interrupted update did not recover from the original operator ZIP');
    assert.equal(state.phase,expectedPhase,JSON.stringify(state));
    const agents=await api('/api/owner/agents');
    assert.equal(agents.http,200,JSON.stringify(agents));
    if (expectedPhase==='COMPLETED') assert.equal(agents.version,version);
    else if (previousVersion) assert.equal(agents.version,previousVersion);
    if(preservation){const read=await api('/api/note?path='+encodeURIComponent(note));assert.equal(read.http,200);assert.equal(read.text,body);}
    if (recovery) assert.equal((await api(faultNote)).http,404,'Recovery left the rejected candidate’s write in the Vault');
    await page.goto(origin+'/settings');await page.waitForTimeout(2000);
    await page.screenshot({path:outfile.replace('.json','.png')});
    fs.writeFileSync(outfile.replace('.json','.verification.json'),JSON.stringify({status:'PASS',state,installed_version:agents.version,elapsed_ms:Date.now()-started,preservation},null,2));
    console.log('PASS signed actual-host group outcome '+state.phase+' for '+version);
  }finally{await browser.close();}
})().catch(error=>{const result={status:'FAIL',error:String(error.message).split('\n')[0]};console.error(JSON.stringify(result));process.exitCode=1;});
