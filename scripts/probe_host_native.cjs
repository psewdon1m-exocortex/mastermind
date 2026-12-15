// Browser screenshot of the real clean-host native session; no Obsidian DOM access.
const {execFileSync}=require('node:child_process');
const path=require('node:path');
const root=path.resolve(__dirname,'..');
const {chromium}=require(path.join(root,'scripts/lib/browser.cjs'));
(async()=>{
  const clean=process.argv.includes('--clean-host');
  const host=clean?'mastermind-clean-install-host':'mastermind-qualification-host',port=clean?18446:18445;
  const prefix=clean?'clean-host':'host';
  const key=execFileSync('docker',['exec',host,'cat','/opt/exocortex/mastermind/secrets/core/bootstrap_access_key'],{encoding:'utf8'});
  const browser=await chromium.launch({headless:true,args:['--host-resolver-rules=MAP mastermind.qualification.test 127.0.0.1:'+port]});
  try{
    const context=await browser.newContext({ignoreHTTPSErrors:true,viewport:{width:1600,height:1000}});
    const page=await context.newPage();
    await page.goto('https://mastermind.qualification.test/');
    await page.getByLabel('Access Key',{exact:true}).fill(key);
    const [login]=await Promise.all([
      page.waitForResponse(response=>response.url().endsWith('/api/auth/login')&&response.request().method()==='POST'),
      page.getByRole('button',{name:'Enter service',exact:true}).click(),
    ]);
    if(login.status()!==200)throw Error('Owner sign-in returned HTTP '+login.status());
    await page.getByRole('heading',{name:'dashboard',exact:true}).waitFor();
    console.log('PASS canonical HTTPS owner sign-in opened Dashboard');
    await page.locator('.sidebar').getByRole('link',{name:'Vault',exact:true}).click();
    await page.getByRole('heading',{name:'vault',exact:true}).waitFor();
    await page.waitForTimeout(4000);
    await page.screenshot({path:path.join(root,'artifacts/'+prefix+'-native-initial.png')});
    if(process.argv.includes('--trust-generated-vault')){
      const inspection=execFileSync('docker',['exec',host,'docker','exec','mastermind-runtime-1','python','-c',
        "import json; from pathlib import Path; p=Path('/vault/current'); assert json.loads((p/'.obsidian/community-plugins.json').read_text())==['mastermind-bridge']; assert not list(p.rglob('*.md')); print('OWN_EMPTY_FIXTURE')"],{encoding:'utf8'}).trim();
      if(inspection!=='OWN_EMPTY_FIXTURE')throw Error('Only the generated empty qualification Vault may be trusted by this probe');
      await page.getByText('First launch: complete the Vault trust prompt in Obsidian below.',{exact:true}).waitFor();
      await page.mouse.click(1085,700);
      await page.getByText('Obsidian connected',{exact:true}).waitFor({timeout:30000});
      await page.screenshot({path:path.join(root,'artifacts/'+prefix+'-native-trusted.png')});
      console.log('PASS native owner trust enabled only the signed Bridge on the empty fixture');
    }
    console.log('Captured the real qualification-host Vault through host Nginx');
  }finally{await browser.close();}
})().catch(error=>{console.error(String(error.message).split('\n').slice(0,5).join('\n'));process.exitCode=1;});
