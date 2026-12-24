"use strict";
const integrations={items:[],pane:"available"};
function updateIntegrationVisibility(){
  const showing=library.kind==="connectors";
  $("integrations-panel").hidden=!showing;
  $("library-description").hidden=showing;
  $("integration-available").hidden=integrations.pane!=="available";
  $("library-content").hidden=showing&&integrations.pane!=="saved";
  $("library-archived").parentElement.hidden=showing&&integrations.pane!=="saved";
  $("integration-saved-count").textContent=library.items.filter(item=>!item.archived).length;
  document.querySelectorAll("[data-integration-pane]").forEach(button=>button.setAttribute("aria-pressed",String(button.dataset.integrationPane===integrations.pane)));
}
async function renderSocialApp(provider){
  const row=document.querySelector(`[data-integration-details="${provider}"]`)?.parentElement;
  if(!row)return;
  const name={linkedin:'LinkedIn',x:'X',meta:'Meta'}[provider];
  const endpoint='/auth/studio/apps/'+provider;
  const trigger=document.createElement('button');
  trigger.className='secondary';
  trigger.type='button';
  trigger.textContent='OAuth app';
  trigger.dataset.oauthApp=provider;
  trigger.setAttribute('aria-haspopup','dialog');
  row.prepend(trigger);
  trigger.onclick=async()=>{
    const dialog=document.createElement('dialog');
    dialog.className='social-settings';
    dialog.setAttribute('aria-labelledby','social-title');
    dialog.innerHTML=`
      <div class="social-head"><h2 id="social-title">${escapeHtml(name)} OAuth app</h2><button type="button" class="secondary" aria-label="Close settings">Close</button></div>
      <p role="status">Loading app settings…</p>`;
    document.body.append(dialog);
    dialog.onclose=()=>{dialog.remove();if(trigger.isConnected)trigger.focus();};
    dialog.querySelector('button').onclick=()=>dialog.close();
    dialog.showModal();
    const status=dialog.querySelector('[role=status]');
    try{
      const response=await fetch(endpoint,{cache:'no-store',redirect:'error'});
      if(response.status===401){
        status.textContent='Sign in to Nexus with GitHub or GitLab to view app settings.';
        return;
      }
      if(!response.ok)throw new Error();
      const data=await response.json();
      if(!dialog.open)return;
      status.textContent=data.configured?'App registered for this workspace.':'Set up one shared app for this workspace.';
      if(data.client_id)status.textContent+=' Client ID · '+data.client_id;
      const section=document.createElement('section');
      section.innerHTML=`
        <h3>Redirect URL</h3>
        <p>${provider==='linkedin'?'In the <a href="https://www.linkedin.com/developers/apps" target="_blank" rel="noopener noreferrer">LinkedIn developer portal</a>, open your app’s Auth tab. Add this exact URL under Authorized redirect URLs and save.':'Add this exact URL to the redirect list in your app’s developer console.'}</p>
        <div class="social-url"><code></code><button type="button" class="secondary">Copy URL</button></div>
        <details><summary>Check a registered URL</summary>
          <label>URL from ${escapeHtml(name)}<input type="text" autocomplete="off" spellcheck="false" placeholder="Paste the registered URL"></label>
          <output aria-live="polite"></output>
        </details>`;
      dialog.append(section);
      const code=section.querySelector('code'), copy=section.querySelector('button');
      code.textContent=data.callback;
      copy.onclick=async()=>{
        try{await navigator.clipboard.writeText(data.callback);copy.textContent='Copied';}
        catch{window.getSelection().selectAllChildren(code);copy.textContent='URL selected';}
        setTimeout(()=>copy.textContent='Copy URL',2200);
      };
      const check=section.querySelector('input'), result=section.querySelector('output');
      check.oninput=()=>{
        const value=check.value;
        result.textContent=!value?'':value===data.callback?'Exact match.':value.trim()===data.callback?'Remove leading or trailing spaces.':value===data.callback+'/'?'Remove the trailing slash.':'Different URL. Add the exact Studio URL above to this app.';
        result.classList.toggle('match',value===data.callback);
      };
      if(!data.editable){
        const note=document.createElement('p');
        note.textContent=data.managed?(data.configured?'The server manages these credentials.':'Ask the server administrator to complete the app credentials.'):'Only a workspace OAuth administrator can change the credentials.';
        dialog.append(note);
        return;
      }
      const form=document.createElement('form');
      form.method='post';form.action=endpoint;
      form.innerHTML=`
        <h3>App credentials</h3>
        <p>Changes apply to everyone. You can update redirect URLs at ${escapeHtml(name)} without changing these credentials.</p>
        <label>${provider==='meta'?'App':'Client'} ID<input name="client_id" required maxlength="4096" autocomplete="off" spellcheck="false"></label>
        <label>${provider==='meta'?'App':'Client'} secret<input name="secret" type="password" required maxlength="4096" autocomplete="new-password"></label>
        <span role="alert"></span>
        <div class="social-buttons"><button type="button" class="secondary">Cancel</button><button type="submit">Save credentials</button></div>`;
      dialog.append(form);
      form.elements.client_id.value=data.client_id||'';
      const edit=document.createElement('button');
      edit.className='secondary';edit.textContent='Change credentials';
      edit.hidden=!data.configured;form.hidden=data.configured;
      dialog.append(edit);
      edit.onclick=()=>{edit.hidden=true;form.hidden=false;form.elements.client_id.focus();};
      form.querySelector('button').onclick=()=>dialog.close();
      form.onsubmit=async event=>{
        event.preventDefault();
        const button=form.querySelector('[type=submit]');
        if(button.disabled)return;
        button.disabled=true;button.textContent='Saving…';
        try{
          const saved=await fetch(endpoint,{method:'POST',body:new FormData(form),redirect:'error',referrerPolicy:'same-origin'});
          if(!saved.ok||!(await saved.json()).configured)throw new Error();
          form.reset();
          if(!dialog.open)return;
          dialog.close();
          renderIntegrationCatalog();
          const next=document.querySelector(`[data-oauth-app="${provider}"]`);
          if(next){next.focus();next.textContent='Credentials saved';setTimeout(()=>next.textContent='OAuth app',2500);}
        }catch{
          form.querySelector('[role=alert]').textContent='Could not save credentials. Check both fields and your administrator access.';
          button.disabled=false;button.textContent='Save credentials';
        }
      };
    }catch{status.textContent='App settings unavailable. Check the Nexus auth service.';}
  };
}
async function renderLinkedInConnection(){
  const row=document.querySelector('[data-integration-details="linkedin"]')?.parentElement;
  if(!row)return;
  const endpoint='/auth/studio/linkedin', panel=document.createElement('div');
  panel.className='linkedin-account';row.closest('article').append(panel);panel.setAttribute('aria-live','polite');panel.textContent='Checking LinkedIn…';
  try{
    const response=await fetch(endpoint,{credentials:'same-origin',cache:'no-store',redirect:'error'});
    const data=await response.json();
    const labels={sign_in_required:'Sign in to Nexus with GitHub or GitLab in this browser.',not_configured:'Open OAuth app to register LinkedIn.',disconnected:'Not connected',expired:'Authorization expired',connected:data.member_name?`Personal publishing connected as ${data.member_name}.`:'Account connected. Choose Publish as myself to post from your profile.'};
    panel.textContent=labels[data.status]||'LinkedIn status unavailable.';
    if(!response.ok||!['connected','expired','disconnected'].includes(data.status))return;
    const form=document.createElement('form');form.method='post';form.action=endpoint;
    form.innerHTML=`
      <input type="hidden" name="action" value="connect">
      <fieldset>
        <legend>LinkedIn permissions</legend>
        <label><input type="radio" name="organization_consent" value="no" checked>
          <span><strong>Profile only</strong> Connect your account without publishing access.</span>
        </label>
        <label><input type="radio" name="organization_consent" value="member">
          <span><strong>Publish as myself</strong> Allow posts from your signed-in LinkedIn profile. You review and confirm each campaign before publishing.</span>
        </label>
        <label><input type="radio" name="organization_consent" value="yes">
          <span><strong>Profile and managed pages</strong> Verify pages and allow publishing. Requires LinkedIn app approval. Connecting won’t publish anything.</span>
        </label>
      </fieldset>
      <button type="submit"></button>`;
    if(data.status==='connected')form.querySelector('fieldset').append('Reconnecting replaces your current permissions.');
    form.querySelector('button').textContent=data.status==='disconnected'?'Connect LinkedIn':'Reconnect LinkedIn';
    const post=body=>fetch(endpoint,{method:'POST',body,credentials:'same-origin',mode:'same-origin',referrerPolicy:'same-origin',redirect:'error'});
    const notice=document.createElement('span');
    form.onsubmit=async event=>{
      event.preventDefault();
      const button=form.querySelector('button');button.disabled=true;
      try{
        const start=await post(new FormData(form));
        if(!start.ok)throw new Error();
        const url=new URL((await start.json()).authorization_url);
        if(url.origin!=='https://www.linkedin.com'||url.pathname!=='/oauth/v2/authorization')throw new Error();
        location.assign(url.href);
      }catch{notice.textContent='Cannot start LinkedIn consent. Check sign-in and app settings.';button.disabled=false;}
    };
    panel.append(form,notice);
    if(data.member_name){
      const campaigns=document.createElement('a');
      campaigns.href='#workbench/campaigns';campaigns.textContent='Open Campaigns';
      panel.append(campaigns);
    }
    if(data.status!=='connected')return;
    for(const target of data.targets){
      const button=document.createElement('button'), result=document.createElement('span');
      button.type='button';button.className='secondary';
      button.textContent=`Verify ${target.workflow_id} → ${target.organization} (${target.urn})`;
      button.onclick=async()=>{
        button.disabled=true;result.textContent='Checking page…';
        try{
          const body=new URLSearchParams({action:'verify',workflow_id:target.workflow_id,urn:target.urn});
          const check=await post(body);
          const answer=await check.json();
          if(!check.ok||answer.status!=='verified'||!Object.keys(target).every(k=>target[k]===answer.target[k]))throw new Error();
          result.textContent='Page access verified. Validate the campaign separately.';
        }catch{result.textContent='Not verified. Check page mapping, grants and role, then refresh.';}
        finally{button.disabled=false;}
      };
      panel.append(button,result);
    }
  }catch{panel.textContent='LinkedIn status unavailable. Check the Nexus auth service.';}
}
function renderIntegrationCatalog(){
  const query=$("integration-search").value.trim().toLocaleLowerCase(),category=$("integration-category").value;
  const items=integrations.items.filter(item=>(!category||item.category===category)&&[item.name,item.summary,...item.capabilities].join(" ").toLocaleLowerCase().includes(query));
  $("integration-count").textContent=`${items.length} of ${integrations.items.length} integrations`;
  $("integration-list").innerHTML=items.length?items.map(item=>`<article class="integration-row"><div class="integration-copy"><h3>${escapeHtml(item.name)}<span>${escapeHtml(item.category)}</span></h3><p>${escapeHtml(item.summary)}</p></div><div class="integration-actions">${badge(item.status,item.studio_support==="studio"||item.active_transport?"ready":"")}${item.connection_count?`<small>${escapeHtml(item.connection_count)} saved · ${escapeHtml(item.enabled_count)} enabled</small>`:""}<button class="secondary" data-integration-details="${escapeHtml(item.id)}">View capabilities</button>${item.studio_area?`<button class="secondary" data-wb-area="${escapeHtml(item.studio_area)}">${item.studio_area==="storage"?"Open file storage":"Open campaigns"}</button>`:""}${item.studio_support==="studio"?`<button class="secondary" ${item.id==="teams"?"data-integration-create":"data-guide-create"}="${escapeHtml(item.id)}">Set up connection</button>`:""}</div></article>`).join(""):'<p class="integration-empty">No matching integrations. Try another name or category.</p>';
  // These settings belong to the Nexus sign-in service, which only a shared workspace has.
  if(state.mode==="team"){
    for(const provider of ["linkedin","x","meta"])void renderSocialApp(provider);
    void renderLinkedInConnection();
  }
}
async function refreshIntegrationCatalog(){
  updateIntegrationVisibility();
  if(library.kind!=="connectors")return;
  try{
    integrations.items=(await api("/api/integrations")).items;
    const category=$("integration-category").value;
    $("integration-category").innerHTML='<option value="">All categories</option>'+[...new Set(integrations.items.map(item=>item.category))].sort().map(category=>`<option value="${escapeHtml(category)}">${escapeHtml(category)}</option>`).join("");
    $("integration-category").value=category;
    $("integration-error").textContent="";renderIntegrationCatalog();updateIntegrationVisibility();
  }catch(error){$("integration-error").textContent=error.message;}
}
async function refreshArcCapabilities(){
  try{
    const items=(await api("/api/capabilities")).items;
    $("arc-capabilities-content").innerHTML=items.map(item=>`<details class="arc-capability"><summary>${escapeHtml(item.name)}</summary><p>${escapeHtml(item.summary)}</p><p class="workspace-scope">${escapeHtml(item.scope)}</p><button class="secondary" data-wb-area="${escapeHtml(item.studio_area||item.id)}">Open controls</button></details>`).join("");
    $("arc-capabilities-error").textContent="";
  }catch(error){$("arc-capabilities-error").textContent=error.message;}
}
$("integration-search").addEventListener("input",renderIntegrationCatalog);
$("integration-category").addEventListener("change",renderIntegrationCatalog);
document.addEventListener("click",async event=>{
  const button=event.target.closest("button");if(!button)return;
  try{
    if(button.dataset.integrationPane){integrations.pane=button.dataset.integrationPane;updateIntegrationVisibility();}
    const identity=button.dataset.integrationDetails||button.dataset.integrationCreate;
    if(!identity)return;
    const item=integrations.items.find(item=>item.id===identity);if(!item)return;
    if(button.dataset.integrationCreate){await openLibraryEditor(undefined,item);return;}
    showDetail(item.name,`<p>${escapeHtml(item.summary)}</p>${badge(item.status)}<h3>Existing capabilities</h3><ul>${item.capabilities.map(value=>`<li>${escapeHtml(value)}</li>`).join("")}</ul><h3>Studio setup</h3><p>${escapeHtml(item.setup)}</p>${item.studio_support==="studio"?`<p>${escapeHtml(item.connection_count)} saved connections · ${escapeHtml(item.enabled_count)} enabled. Account or endpoint access is checked only when you run a connection test.</p>`:'<p class="callout">This entry describes a built-in runtime integration. Browsing it does not connect an account or enable actions.</p>'}`);
  }catch(error){$("integration-error").textContent=error.message;}
});
window.addEventListener("studio-resource-saved",event=>{if(event.detail.kind==="connectors"){integrations.pane="saved";updateIntegrationVisibility();}});
window.addEventListener("hashchange",()=>{if(view()==="workspace")refreshArcCapabilities();});
function initializeIntegrations(){refreshIntegrationCatalog();if(view()==="workspace")refreshArcCapabilities();}
if(state.ready)initializeIntegrations();else window.addEventListener("studio-ready",initializeIntegrations,{once:true});
