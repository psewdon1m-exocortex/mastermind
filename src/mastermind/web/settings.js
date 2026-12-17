import { mountBackupPolicy } from './backup-policy.js';
import { mountServiceLogs } from './service-logs.js';
import { openAgentInitialization } from './agent-initialize.js';
import {state,$,$$,api,escape,card,reorder,poll,humanBytes,stamp,bind,pending,dialog,confirmation,notice,preferences,download,opaqueInput} from './ui.js';
import {hashFile} from './crusher.js';
import {wyvernCard} from './wyvern.js';
import {openGroupUpdates} from './group-updates.js';
import {componentPanel, bindComponentUpdates} from './component-updates.js';
import {contextIndexingCard} from './context-indexing.js';
import {gryphonCard} from './gryphon.js';

const operationLabel=kind=>({backup:'Service snapshot',restore:'Service restore',vault:'Vault ZIP',vault_restore:'Vault restore',portable:'Vault copy',logs:'Archived logs'})[kind]||kind;

export async function startOperation(kind,file=null,resume=null,accessKey=null){
  let identifier=resume,stop=()=>{},finished=false;
  const restoring=()=>kind==='restore'||kind==='vault_restore';
  const controller=new AbortController(),viewSignal=state.viewController?.signal;
  const abort=()=>controller.abort();viewSignal?.addEventListener('abort',abort,{once:true});
  const modal=dialog(kind==='vault_restore'?'Restore Vault ZIP':kind==='restore'?'Restore snapshot':kind==='vault'?'Download Vault ZIP':kind==='portable'?'Download Vault copy':kind==='logs'?'Download archived logs':'Create and download snapshot',
    '<p data-stage>Preparing…</p><div class="progress" role="progressbar" aria-label="Maintenance progress" aria-valuemin="0" aria-valuemax="100"><span></span></div><div data-details></div>',
    {dirtyGuard:false,onClose:()=>{stop();abort();viewSignal?.removeEventListener('abort',abort);}});
  const request=(route,options={})=>api(route,{...options,signal:controller.signal});
  const route=()=>'/api/owner/operations/'+identifier;
  function stage(text){if(modal.element.isConnected)$('[data-stage]',modal.element).textContent=text;}
  function render(record){if(!modal.element.isConnected)return;stage(record.stage.replaceAll('_',' '));$('.progress span',modal.element).style.width=record.progress+'%';$('.progress',modal.element).setAttribute('aria-valuenow',record.progress);}
  const passwordInput='<label>Archive password<textarea data-archive-password class="secret" autocomplete="off" spellcheck="false"></textarea></label>';
  const archiveMessage=code=>({VAULT_ZIP_PASSWORD_REQUIRED:'Enter the Access Key used to create this ZIP.',VAULT_ZIP_PASSWORD_INVALID:'The archive did not accept that password.'})[code]||'';
  async function inspect(record,password){
    modal.error.textContent='';
    await request(route()+'/confirm',{method:'POST',body:{action:'inspect',sha256:record.sha256,...(password?{password}:{})}});
    stop=poll(check,1000);
  }
  async function check(){
    if(!modal.element.isConnected){stop();return;}
    try{
      const record=await request(route(),{allow401:true});render(record);if(!modal.element.isConnected)return;const details=$('[data-details]',modal.element);
      if(record.state==='UPLOADED'){
        stop();modal.error.textContent=archiveMessage(record.error);
        details.innerHTML='<p>The complete archive is staged. Verify it before deciding whether to restore.</p>'+(kind==='vault_restore'?passwordInput:'')+'<button data-inspect>Inspect staged archive</button>';
        const input=$('[data-archive-password]',details),password=input?opaqueInput(input):null;
        $('[data-inspect]',modal.element).onclick=e=>pending(e.target,()=>inspect(record,password?.value()));
      }else if(record.state==='AWAITING_CONFIRMATION'){
        stop();const data=record.inspection;
        const vault=kind==='vault_restore';
        details.innerHTML=vault
          ?`<p>Verified Obsidian Vault ZIP</p><p>${data.notes} notes · ${data.files} files · ${data.directories} folders · ${escape(humanBytes(data.expanded_bytes))} expanded</p><p>Vault root: ${escape(data.root_prefix||'archive root')}</p>${data.files===0?'<p class="danger">This archive contains no files. Restoring it removes all current Vault files.</p>':''}<p class="danger">Replaces all Vault files, including Obsidian settings and plugins. Current Mastermind settings and connections stay in place. Active sessions, Shared links and Crusher access codes end. The previous generation is retained until verification, then removed.</p><button data-restore class="danger">Restore this Vault</button>`
          :`<p>Verified snapshot: ${escape(stamp(Date.parse(data.manifest.boundary)/1000))}</p><p>${data.notes} notes · ${escape(humanBytes(data.manifest.expanded_bytes))} expanded · schema ${data.manifest.schema}</p><p class="danger">Restore replaces the current Vault and mandatory service state, creates a safety backup, and ends active sessions.</p><button data-restore class="danger">Restore this snapshot</button>`;
        modal.error.textContent=archiveMessage(record.error);
        const restoreButton=$('[data-restore]',details);
        if(vault&&data.encrypted)restoreButton.insertAdjacentHTML('beforebegin',passwordInput);
        const input=$('[data-archive-password]',details),password=input?opaqueInput(input):null;
        restoreButton.onclick=()=>confirmation(vault?'Replace current Vault':'Replace current state',vault?'Replace the complete Vault with this verified archive? Keep a downloaded copy of the current Vault if you want to return to it after completion.':'Restore this verified snapshot and end active sessions?',async()=>{
          const value=password?.value();
          if(password&&!value)throw Error('Enter the archive password.');
          await api(route()+'/confirm',{method:'POST',body:{action:'restore',sha256:record.sha256,...(value?{password:value}:{})}});
          await startOperation(kind,null,identifier);
        },vault?'Restore Vault':'Restore snapshot');
      }else if(record.state==='COMPLETED'&&!finished){
        finished=true;stop();
        if(!restoring()){
          if (!record.download_consumed) download(route()+'/download');details.innerHTML=`<p>The archive is ready. Your browser is downloading ${escape(humanBytes(record.size))}.</p><p>The server copy is removed when this transfer ends. If interrupted, create a fresh archive.</p><p class="muted">SHA-256: ${escape(record.sha256)}</p>`;
        }else details.textContent='Restore completed. Sign in again.';
        notice(restoring()?'Restore completed.':'Archive ready for download.');
      }else if(['FAILED','INTERRUPTED'].includes(record.state)){stop();modal.error.textContent=record.error||record.state;}
      else if(record.state==='WAITING_UPLOAD'){stop();details.textContent='Upload did not finish. Remove this operation and select the file again.';}
    }catch(error){if(error.status===401){stop();modal.error.textContent='Session ended. Sign in again and check the operation in Settings.';}else if(error.name!=='AbortError')throw error;}
  }
  try{
    const record=resume?await request(route()):await request('/api/owner/operations',{method:'POST',body:{kind,...(file?{size:file.size}:{}),...(accessKey!==null?{access_key:accessKey}:{})}});
    accessKey=null;
    identifier=record.id;kind=record.kind;render(record);
    if(file){
      modal.setBusy(true);
      const expected=await hashFile(file,p=>stage('Checking archive integrity · '+Math.round(p*100)+'%'),controller.signal);
      stage('Uploading archive…');
      const response=await fetch(route()+'/content',{method:'PUT',body:file,signal:controller.signal,credentials:'same-origin',headers:{'X-CSRF-Token':state.session.csrf}});
      const received=await response.json();
      if(!response.ok)throw Error(received.error?.message||'Recovery upload failed.');
      if(received.sha256!==expected)throw Error('The received archive does not match the selected file.');
      await request(route()+'/confirm',{method:'POST',body:{action:'inspect',sha256:expected}});
    }
    stop=poll(check,1000);
  }catch(error){if(error.name!=='AbortError')modal.error.textContent=error.message;}
  finally{modal.setBusy(false);}
  return identifier;
}

function chooseRestore(kind){
  const vault=kind==='vault_restore';
  const modal=dialog(vault?'Restore Vault ZIP':'Restore ZIP snapshot',`<p>${vault?'Select a trusted ZIP of a complete Obsidian Vault. Its root contains the notes, attachments and .obsidian folder. Plugins in this archive will run inside Obsidian after restore. Mastermind settings and connections are preserved.':'Select an encrypted Mastermind recovery snapshot. It restores the Vault and mandatory service state.'}</p><p>The archive is inspected before any replacement. Maximum ZIP size: 8 GiB.</p><label class="sr-only" for="restore-file">${vault?'Vault ZIP':'Recovery ZIP'}</label><input id="restore-file" type="file" accept=".zip,application/zip" hidden><button data-browse-archive>Choose ZIP file</button>`);
  const input=$('#restore-file',modal.element);
  $('[data-browse-archive]',modal.element).onclick=()=>input.click();
  input.onchange=async()=>{
    const file=input.files[0];if(!file)return;
    if(!file.size||file.size>8*1024**3){modal.error.textContent='Choose a non-empty ZIP of at most 8 GiB.';input.value='';return;}
    await startOperation(kind,file);
  };
}

function downloadVaultZip(){
  const modal=dialog('Download Vault ZIP','<form class="security-access-form"><label>Current Access Key<textarea class="secret" name="access" autocomplete="current-password" spellcheck="false"></textarea></label><p>This Access Key protects the files in the ZIP.</p><button type="submit">Create encrypted ZIP</button></form>');
  const secret=opaqueInput($('[name=access]',modal.element));
  $('form',modal.element).onsubmit=event=>{
    event.preventDefault();
    const key=secret.value();
    if(!key){modal.error.textContent='Enter the current Access Key.';return;}
    secret.reset();modal.close(true);
    void startOperation('vault',null,null,key);
  };
}

function rotateAccessKey(){const modal=dialog('Security',`<form class="security-access-form"><label>Current Access Key<textarea class="secret" name="current" autocomplete="current-password" spellcheck="false"></textarea></label><label>New Access Key<textarea class="secret" name="next" autocomplete="new-password" spellcheck="false"></textarea></label><label>Repeat New Access Key<textarea class="secret" name="confirmation" autocomplete="new-password" spellcheck="false"></textarea></label><p>Applying a new key revokes every other operator session.</p><button type="submit">Change Access Key</button></form>`);
  modal.element.classList.add('security-access-overlay');
  const current=opaqueInput($('[name=current]',modal.element)),next=opaqueInput($('[name=next]',modal.element)),confirmation=opaqueInput($('[name=confirmation]',modal.element));
  $('form',modal.element).onsubmit=async e=>{e.preventDefault();await pending($('button[type=submit]',modal.element),async()=>{if(next.value()!==confirmation.value()){modal.error.textContent='The new values do not match exactly.';return;}try{state.session=await api('/api/auth/rotate',{method:'POST',body:{current_access_key:current.value(),new_access_key:next.value(),confirm_access_key:confirmation.value()}});current.reset();next.reset();confirmation.reset();modal.close(true);document.dispatchEvent(new Event('credentials-rotated'));notice('Access Key changed. Other sessions ended.');}catch(error){modal.error.textContent=error.message;}});};}

function connectionForm(kind,connection,refresh){const token=kind==='token';const modal=dialog(token?'Replace Kernel token':'Change Kernel URL',`<p>${token?'The new credential is tested through Kernel and Volt before activation. All browser sessions will end.':'The server verifies the proposed Kernel origin with its current credential before saving it.'}</p><form><label>${token?'New Kernel service token':'Kernel URL'}<input name="value" ${token?'type="password" autocomplete="new-password"':'type="url" required'} value="${token?'':escape(connection.url||'')}"></label><button type="submit">Verify and apply</button></form>`);
  $('form',modal.element).onsubmit=async e=>{e.preventDefault();await pending($('button[type=submit]',modal.element),async()=>{try{await api('/api/owner/connection',{method:'POST',body:{[kind]:$('[name=value]',modal.element).value}});modal.close(true);if(token){state.session=null;document.dispatchEvent(new Event('session-expired'));notice('Kernel token changed. Sign in again.');}else{await refresh();notice('Kernel URL verified and saved.');}}catch(error){modal.error.textContent=error.message;}});};}

export async function settings(root){
  root.classList.add('settings-page');
  root.innerHTML=`<div class="grid settings-grid">${card('appearance','Appearance',`<div class="group"><h3>Color correction</h3><p>Changes preview immediately and apply to both authenticated views and sign-in.</p><div class="row settings-color-row"><input type="color" aria-label="Accent preview" data-color value="${state.prefs.accent}"><label class="sr-only" for="accent-hex">Accent hex</label><input id="accent-hex" data-hex value="${state.prefs.accent}" spellcheck="false"><button data-reset-color>Reset color</button><button data-apply-color>Apply color</button></div><p data-accent-error class="error-message" role="alert"></p></div><div class="group"><h3>Left menu position</h3><p>Reveal the Sidebar from the edge or keep it fixed on wide screens.</p><label class="inline"><input type="checkbox" data-sidebar ${state.prefs.sidebar==='auto'?'checked':''}>Auto open and hide sidebar on mouse hover</label></div>`,{wide:true})}
  ${card('security','Security',`<div class="group"><h3>Changing Access Key</h3><p>Changing the Access Key ends all other active browser sessions.</p><button class="action" data-rotate>Change Access Key</button></div><div class="group"><h3>Connection with Kernel</h3><div data-connection>Loading connection…</div><button class="security-token-action" data-kernel-token>Change secure Kernel access token</button></div>`,{wide:true})}
  ${card('backup','Backup',`<div class="group backup-manual-group"><h3>Manual snapshot</h3><p>The encrypted snapshot includes the full Vault, Mastermind settings and mandatory service state. Recovery keys are stored separately. Vault ZIP contains the Obsidian folder, including attachments and plugins, with files encrypted using your current Access Key.</p><div class="backup-action-grid"><button class="action" data-backup>Create and download snapshot</button><button class="action" data-vault-backup>Download Vault ZIP</button></div></div>
    <div class="group backup-neptune-group"><h3>Automatic backup to Saturn</h3><p>Configure automatic backups for the pipelines enrolled in Saturn.</p><div data-agents>Checking backup worker…</div><div data-backup-policy></div><div class="row settings-actions"><button data-agent-init>Connect backup worker</button><button class="backup-unlink-action" data-agent-unlink hidden>Disconnect backup worker</button></div><details class="backup-agent-details"><summary>Agent details</summary><p data-agent-meta></p><button data-agent-refresh>Refresh status</button></details></div>
    <div class="group backup-restore-group"><h3>Restore local backup</h3><p>Choose an encrypted service snapshot or an Obsidian Vault ZIP. The selected archive is verified before replacement.</p><div class="backup-action-grid"><button class="action" data-restore-file>Restore ZIP snapshot</button><button class="action" data-vault-restore-file>Restore Vault ZIP</button></div></div>
    <div class="group backup-maintenance-group"><h3>Recent maintenance operations</h3><div data-operations class="list"></div></div>`,{wide:true})}
  ${card('components','Component updates',componentPanel,{wide:true})}
  ${card('updates','Updates',`<div class="group"><h3>Update pipeline</h3><p>Core, Runtime and Worker update together through the local Servitor.</p><p>Installed version: <strong class="accent" data-version>Loading…</strong></p><div class="status-line"><span>Local update helper</span><span data-updater>Not verified</span></div><div class="status-line"><span>Approved release registry</span><span data-registry>Not checked</span></div><button class="action" data-update-check>Check for updates</button><p data-update-state></p></div>`,{wide:true})}
  ${card('logs','Logs','<div data-service-logs></div>',{wide:true})}
  ${card('timezone','Activity timezone',`<div class="group"><h3>Calendar timezone</h3><p>Changes day grouping. Historical UTC events remain unchanged.</p><label class="sr-only" for="activity-timezone">Calendar timezone</label><input id="activity-timezone" data-timezone value="${escape(state.prefs.timezone)}" placeholder="Europe/Istanbul"></div>`,{wide:true})}</div>`;
  $('.grid',root).insertAdjacentHTML('beforeend',card('wyvern','Wyverne Connection','<div data-wyvern>Checking LLM gateway…</div>',{wide:true}));
  const stopWyvern = wyvernCard(root);
  $('.grid',root).insertAdjacentHTML('beforeend',card('gryphon','Gryphon Connection','<div data-gryphon class="bot-connection-groups">Checking messaging gateway…</div>',{wide:true}));
  const stopGryphon = gryphonCard(root);
  let neptuneUnlinking=false;
  const stopPolicy = mountBackupPolicy($('[data-backup-policy]', root), {service: 'mastermind', base: '/api/owner/neptune/policy', headers: () => ({'X-CSRF-Token': state.session?.csrf || ''})});
  const stopLogs = mountServiceLogs($('[data-service-logs]', root), {base: '/api/logs?history=true', beforeParam: 'before', onDownload: () => startOperation('logs')});

  $('.grid',root).insertAdjacentHTML('beforeend',card('context_indexing','Obsidian & Weaver','<div data-context-indexing>Checking context-indexing…</div>',{wide:true}));
  void contextIndexingCard(root);
  $$('[data-card]',root).forEach(item=>item.classList.add('settings-card'));
  reorder($('.grid',root),'settings');let connection={},agentTick=0,initialization={state:'IDLE'};
  const preview=value=>{if(/^#[\da-f]{6}$/i.test(value)){document.documentElement.style.setProperty('--accent',value);$('[data-color]',root).value=value;$('[data-hex]',root).value=value;}};
  $('[data-color]',root).oninput=e=>preview(e.target.value);$('[data-hex]',root).oninput=e=>preview(e.target.value);
  bind(root,'click','[data-reset-color]',()=>preview('#00A8FF'));bind(root,'click','[data-apply-color]',(e,b)=>pending(b,async()=>{try{await preferences({accent:$('[data-hex]',root).value});$('[data-accent-error]',root).textContent='';notice('Accent saved.');}catch(error){$('[data-accent-error]',root).textContent=error.message;document.documentElement.style.setProperty('--accent',state.prefs.accent);}}));
  $('[data-sidebar]',root).onchange=async e=>{const before=state.prefs.sidebar;e.target.disabled=true;try{await preferences({sidebar:e.target.checked?'auto':'fixed'});}catch(error){e.target.checked=before==='auto';notice(error.message,true);}finally{e.target.disabled=false;}};
  $('[data-timezone]',root).onchange=async e=>{e.target.disabled=true;try{await preferences({timezone:e.target.value});notice('Timezone saved.');}catch(error){e.target.value=state.prefs.timezone;notice(error.message,true);}finally{e.target.disabled=false;}};
  async function refreshConnection(){connection=await api('/api/owner/connection');if(root.isConnected)$('[data-connection]',root).innerHTML=`<label class="sr-only" for="mastermind-kernel-url">Kernel URL</label><input id="mastermind-kernel-url" type="url" data-kernel-url value="${escape(connection.url||'')}" placeholder="https://kernel.example.com"><div class="status-line"><span>Kernel Core</span><span class="${connection.state==='VERIFIED'?'success':'danger'}">${escape(connection.state)}<i aria-hidden="true" class="security-status-square"></i></span></div>`;}
  bind(root,'click','[data-rotate]',rotateAccessKey);bind(root,'change','[data-kernel-url]',async(e,b)=>{const url=b.value.trim();if(url===connection.url)return;try{await api('/api/owner/connection',{method:'POST',body:{url}});await refreshConnection();notice('Kernel URL verified and saved.');}catch(error){b.value=connection.url||'';notice(error.message,true);}});bind(root,'click','[data-kernel-token]',()=>connectionForm('token',connection,refreshConnection));
  bind(root,'click','[data-backup]',(e,b)=>pending(b,()=>startOperation('backup')));
  bind(root,'click','[data-vault-backup]',downloadVaultZip);
  bind(root,'click','[data-restore-file]',()=>chooseRestore('restore'));
  bind(root,'click','[data-vault-restore-file]',()=>chooseRestore('vault_restore'));
  bind(root,'click','[data-logs-download]',(e,b)=>pending(b,()=>startOperation('logs')));
  async function agents(){
    const result=await api('/api/owner/agents');if(!root.isConnected)return;
    initialization=result.neptune_initialization;
    const running=['REQUESTED','INSTALLING','ENROLLING'].includes(initialization.state), n=result.neptune, linked=n.state==='LINKED';
    const link=$('[data-agent-init]',root), unlink=$('[data-agent-unlink]',root);
    const unlinking=n.state==='UNLINKING';
    link.hidden=(linked||unlinking)&&!running;unlink.hidden=(!linked&&!unlinking)||running;link.disabled=unlinking;unlink.disabled=neptuneUnlinking;
    unlink.textContent=unlinking?'Retry backup disconnection':'Disconnect backup worker';
    link.textContent=running?'View initialization progress':n.state==='PARTIAL_CONFIGURATION'?'Repair backup pipelines':'Connect backup worker';
    $('[data-agents]',root).innerHTML=`<div class="status-line"><span>Servitor backup worker:</span><span class="${linked?'success':'danger'}">${escape(linked?'Reachability':n.state.replaceAll('_',' '))}<i aria-hidden="true" class="backup-status-square"></i></span></div>${initialization.state!=='IDLE'?`<p>Initialization: ${escape(initialization.state)} · ${escape(initialization.job_id||initialization.request_id)}${initialization.error?' · '+escape(initialization.error):''}<br><button data-agent-review>Review initialization</button></p>`:''}`;
    $('[data-agent-meta]',root).textContent=`Archive last success: ${stamp(n.archive_last_success_at)} · Mirror last success: ${stamp(n.mirror_last_success_at)} · Archive generation: ${n.archive_generation??'Unknown'} · Mirror generation: ${n.mirror_generation??'Unknown'}`;
    $('[data-updater]',root).textContent=result.updater.state;$('[data-version]',root).textContent=result.version;
  }
  function agentDialog() {
    return openAgentInitialization({ component: 'Servitor Backup', service: 'mastermind',
      description: 'Initialize or repair this service connection through the local Servitor.',
      codeLabel: 'One-time setup code', profile: 'Use a setup code for a recovery archive, a Vault mirror with a resource reader, or both.',
      initialize: input => api('/api/owner/agents/neptune/enroll', {method: 'POST', body: {code: input.enrollment_code, request_id: input.request_id}}),
      observe: () => api('/api/owner/agents/neptune/initialization'),
      recover: async hint => { const job = await api('/api/owner/agents/neptune/initialization'); return job.state !== 'IDLE' && (!hint?.request_id || hint.request_id === job.request_id) ? job : null; },
      verify: async () => { const observed = await api('/api/owner/agents'); return {ready: observed.neptune.state === 'LINKED', message: 'The selected backup pipelines are not verified.'}; },
      onComplete: agents,
    });
  }
  async function observeNeptuneUnlink(id) {
    try {
      for(let attempt=0;attempt<600;attempt++){
        const job=await api('/api/owner/helper-updates/jobs/'+encodeURIComponent(id));
        if(job.state==='COMPLETED'){notice('Backup worker disconnected from Mastermind. Automatic backups are off.');await agents();return;}
        if(job.state==='FAILED')throw Error(job.message||'Backup disconnection failed');
        await new Promise(resolve=>setTimeout(resolve,1500));
      }
      throw Error('The backup worker is still finishing an accepted transfer. Check agent status before retrying.');
    }catch(error){notice(error.message,true);}finally{neptuneUnlinking=false;const button=$('[data-agent-unlink]',root);if(button)button.textContent='Disconnect backup worker';await agents();}
  }
  function unlinkNeptune(){
    confirmation('Disconnect backup worker',
      'The enrolled automatic backups will stop. Saved backups remain in Saturn. Other services and the shared backup worker stay connected. Mastermind will need a new setup code to link again.',
      async()=>{neptuneUnlinking=true;const button=$('[data-agent-unlink]',root);button.disabled=true;button.textContent='Disconnecting backup worker…';
        try{const job=await api('/api/owner/agents/neptune/unlink',{method:'POST',body:{}});void observeNeptuneUnlink(job.id);}
        catch(error){neptuneUnlinking=false;button.textContent='Disconnect backup worker';button.disabled=false;throw error;}
      },'Unlink agent');
  }
  bind(root,'click','[data-agent-unlink]',()=>unlinkNeptune());
  bind(root,'click','[data-agent-refresh]',(e,b)=>pending(b,agents));bind(root,'click','[data-agent-init]',()=>agentDialog());bind(root,'click','[data-agent-review]',()=>agentDialog());
  const observeComponentUpdate = bindComponentUpdates(root);
  bind(root,'click','[data-update-check]',()=>openGroupUpdates());
  bind(root,'click','[data-op-review]',(e,b)=>startOperation(b.dataset.opKind,null,b.dataset.opReview));
  const rollbackButton=document.createElement('button');rollbackButton.className='action settings-secondary-action';rollbackButton.textContent='Return to previous version';rollbackButton.dataset.versionRollback='';$('[data-update-check]',root).after(rollbackButton);
  rollbackButton.onclick=()=>openGroupUpdates({rollback:true});
  bind(root,'click','[data-op-delete]',(e,b)=>{const id=b.dataset.opDelete;confirmation('Remove staged operation','Remove this completed or abandoned operation and its staged archive?',async()=>{await api('/api/owner/operations/'+id,{method:'DELETE'});await refresh();},'Remove staged files');});
  async function refresh(){const [ops,updates]=await Promise.all([api('/api/owner/operations'),api('/api/owner/updates')]);if(!root.isConnected)return;
    observeComponentUpdate(updates);
    $('[data-operations]',root).innerHTML=ops.length?ops.map(op=>{const restoring=['restore','vault_restore'].includes(op.kind);return `<div class="list-row"><div>${escape(operationLabel(op.kind))} · ${escape(op.stage.replaceAll('_',' '))}<br><small>${escape(stamp(op.created_at))}${op.error?' · '+escape(op.error):''}</small></div><span>${op.size?escape(humanBytes(op.size)):''}</span><div class="row-actions">${restoring?`<button data-op-review="${op.id}" data-op-kind="${escape(op.kind)}">Review</button>`:''}${op.state==='COMPLETED'&&!restoring&&!op.download_consumed?`<a download href="/api/owner/operations/${op.id}/download">Download</a>`:''}<button data-op-delete="${op.id}" ${['RUNNING','RECEIVING'].includes(op.state)?'disabled':''}>Remove</button></div></div>`;}).join(''):'<p class="empty">No staged maintenance operations.</p>';
    $('[data-update-state]',root).textContent='Update state: '+(updates.phase||updates.state)+(updates.error?' · '+updates.error:'');if(Date.now()-agentTick>15000){agentTick=Date.now();await agents();}}
  await refreshConnection();const stop=poll(refresh,3000);return()=>{stop();stopWyvern();stopGryphon();stopPolicy();stopLogs();document.documentElement.style.setProperty('--accent',state.prefs.accent);};
}
