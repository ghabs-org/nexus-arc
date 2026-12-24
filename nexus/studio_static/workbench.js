"use strict";
const wb={area:"memory",data:{},cleanupBusy:false,cleanupAvailable:false,connectionBusy:false,campaign:null,checkpoint:null,controlsRevision:0,areas:["memory","checkpoints","agents","campaigns","analytics","transcription","decisions","controls","router","openclaw","storage","readiness"]};
const wbPlatformNames={linkedin:"LinkedIn",discord:"Discord",x:"X",meta_facebook:"Facebook",meta_instagram:"Instagram"};
let decisionModels=[];
async function refreshDecisionPresets(){
  const select=$("wb-decision-preset");if(!select)return;
  try{
    const items=typeof loadDecisionModels==="function"?await loadDecisionModels():(await api("/api/catalog/decisionmodels")).items.filter(item=>!item.archived);
    decisionModels=items;
    const current=select.value;
    select.innerHTML='<option value="">Custom backend & model</option>'+decisionModels.map(m=>`<option value="${escapeHtml(m.id)}">${escapeHtml(m.name)} (${escapeHtml(m.data.backend)} · ${escapeHtml(m.data.model)})</option>`).join("");
    if(current)select.value=current;
  }catch{}
}
function openWorkbench(area){wb.area=wb.areas.includes(area)?area:"memory";const target="#workbench/"+wb.area;if(location.hash===target)refreshWorkbench();else location.hash=target;}
function wbError(error){$("wb-error").textContent=error.message||String(error);}
function wbRows(items,render,copy="No records yet."){return items.length?items.map(render).join(""):`<p class="integration-empty">${escapeHtml(copy)}</p>`;}
function wbAgentChoices(){const fallback=$("wb-delegate-default").value;$("wb-delegate-default").innerHTML=state.agents.filter(item=>item.document).map(item=>`<option value="${escapeHtml(item.id)}">${escapeHtml(item.document.metadata?.name||item.id)}</option>`).join("");if(fallback)$("wb-delegate-default").value=fallback;const coordinator=$("wb-coordinator-provider").value;$("wb-coordinator-provider").innerHTML=providerOptions(coordinator||"codex");const selected=new Set([...$("wb-delegate-agents").selectedOptions].map(option=>option.value));$("wb-delegate-agents").innerHTML=state.agents.filter(item=>item.document).map(item=>`<option value="${escapeHtml(item.id)}" ${selected.has(item.id)?"selected":""}>${escapeHtml(item.document.metadata?.name||item.id)}</option>`).join("");const provider=$("wb-delegate-provider").value;$("wb-delegate-provider").innerHTML=providerOptions(provider,true);}
async function wbRun(run){showRun(run);try{await pollRun(run.id,updateRunDetail);}catch(error){notify(error.message);}finally{await refreshRuns();await refreshSessions();await refreshWorkbench();if(view()==="library")await refreshOperationResults();}}
function renderMemory(){const query=$("wb-memory-search").value.trim().toLowerCase(),archived=$("wb-memory-archived").checked;const items=(wb.data.memory||[]).filter(item=>(archived||!item.archived)&&String(item.title).toLowerCase().includes(query));$("wb-memory-list").innerHTML=wbRows(items,item=>`<article class="library-row"><div><h3>${escapeHtml(item.title)}</h3><p>${escapeHtml(item.provider||"Provider default")} · ${escapeHtml(new Date(item.updated_at).toLocaleString())} ${item.archived?badge("Archived"):""}</p></div><div class="card-actions"><button class="secondary" data-wb-memory-view="${escapeHtml(item.id)}">Read history</button><button class="secondary" data-wb-memory-edit="${escapeHtml(item.id)}">Rename / archive</button><a class="button-link" download="conversation-${escapeHtml(item.id)}.json" href="/api/workbench/memory/${encodeURIComponent(item.id)}/export">Export</a>${!item.archived?`<button data-session="${escapeHtml(item.id)}">Continue</button>`:""}</div></article>`,"Conversations appear here after a chat run completes.");}
function renderCheckpoints(data){$("wb-checkpoints-list").innerHTML=wbRows(data.runs,run=>{const checkpoint=data.items.find(item=>item.run_id===run.id);return `<article class="library-row"><div><h3>${escapeHtml(run.task)}</h3><p>${badge(run.status,run.status)} · ${escapeHtml(run.id)}</p></div><div class="card-actions"><button class="secondary" data-wb-capture="${escapeHtml(run.id)}">Capture current state</button>${checkpoint?`<button data-wb-checkpoint="${escapeHtml(checkpoint.id)}">Inspect checkpoint</button>`:""}</div></article>`;},"Canvas checkpoints appear when a workflow completes, pauses or fails.");}
async function showCheckpoint(identity){const item=await api(`/api/workbench/checkpoints/${encodeURIComponent(identity)}`);wb.checkpoint=item;const run=await api(`/api/runs/${encodeURIComponent(item.run_id)}`);showDetail("Workflow checkpoint",`<p>${escapeHtml(item.task)}</p>${badge(run.status,run.status)}<p class="workspace-scope">Completed nodes are retained. A state change requires a fresh checkpoint review.</p>${item.state.graph.nodes.map(node=>`<details class="arc-capability"><summary>${escapeHtml(node.name)} · ${escapeHtml(item.state.nodes[node.id]||"unfinished")}</summary><pre class="workbench-output">${escapeHtml(item.state.outputs[node.id]||"No saved output")}</pre></details>`).join("")}<div class="card-actions">${run.status==="waiting"?'<button data-wb-resume="approve">Approve and resume</button><button class="secondary" data-wb-resume="reject">Reject</button>':["failed","interrupted"].includes(run.status)?'<button data-wb-resume="retry">Resume unfinished steps</button>':""}</div>`);}
function linkedinLabel(t){return t.kind==="member"?`Publish as myself · ${t.name} (${t.urn})`:`${t.workflow_id} → ${t.organization} (${t.urn})`;}
function refreshLinkedInOptions(){
 const select=document.querySelector('.wb-linkedin-target');if(!select)return;
 const targets=wb.data.linkedinTargets||[], previous=select.value?JSON.parse(select.value):wb.campaign?.linkedin_target;
 select.required=targets.length>0;
 select.replaceChildren(new Option(targets.length?'Choose a LinkedIn destination':'Connect a publishing account in Connectors',''));
 for(const t of targets){const value=JSON.stringify(t);select.add(new Option(linkedinLabel(t),value,false,!!previous&&Object.keys(t).every(k=>t[k]===previous[k])));}
}
function addChannel(platform="linkedin",data={}){if(document.querySelector(`.wb-channel[data-platform="${platform}"]`))throw new Error("That channel is already in this draft.");const node=document.createElement("fieldset");node.className="wb-channel";node.dataset.platform=platform;node.innerHTML=`<legend>${escapeHtml(wbPlatformNames[platform])}</legend><label>Post copy<textarea class="wb-post-copy" rows="4" required maxlength="65000">${escapeHtml(data.copy||"")}</textarea></label><label>Link preview URL (optional)<input class="wb-post-link" type="url" value="${escapeHtml(data.metadata?.link_url||"")}"></label><label>Media URLs (one HTTPS URL per line, optional)<textarea class="wb-post-media" rows="2">${escapeHtml((data.media_refs||[]).join("\n"))}</textarea></label>${platform==="x"?`<label class="check-label"><input class="wb-thread" type="checkbox" ${data.metadata?.thread_mode?"checked":""}> Split long copy into a thread</label>`:""}<button class="secondary" type="button" data-wb-remove-channel>Remove channel</button>`;$("wb-campaign-channels").appendChild(node);
 if(platform==='linkedin'){
  const label=document.createElement('label');label.textContent='LinkedIn destination (verify with Validate)';
  const select=document.createElement('select');select.className='wb-linkedin-target';select.required=true;
  label.appendChild(select);node.querySelector('legend').after(label);
  const source=document.createElement('label');source.textContent='Saved workflow run ID (optional; keep only the exact LinkedIn excerpt below)';
  const field=document.createElement('input');field.className='wb-linkedin-run';field.value=wb.campaign?.source_run_id||'';
  const load=document.createElement('button');load.type='button';load.textContent='Load saved output';load.className='secondary';
  load.onclick=async()=>{try{
   const id=field.value.trim(),copy=node.querySelector('.wb-post-copy');
   if(!id||copy.value)throw new Error('Provide a run ID and clear the copy before importing.');
   const run=await api(`/api/runs/${encodeURIComponent(id)}`);
   if(run.kind!=='workflow'||run.status!=='completed'||!run.output)throw new Error('Select a completed workflow with saved text.');
   if(!copy.value&&field.value.trim()===id)copy.value=run.output;
  }catch(error){wbError(error);}};
  source.append(field,load);label.after(source);refreshLinkedInOptions();
 }
}
function newCampaign(record=null){wb.campaign=record;$("wb-campaign-form").reset();$("wb-campaign-form").elements.name.value=record?.name||"";$("wb-campaign-form").elements.audience.value=record?.state.campaign.audience||"";$("wb-campaign-channels").replaceChildren();if(record)record.state.content_bundle.platforms.forEach(item=>addChannel(item.platform,item));else addChannel();$("wb-campaign-save").textContent=record?"Save revised draft":"Save draft";$("wb-campaign-editing").textContent=record?`Editing revision ${record.revision}. Saving clears earlier validation and approval.`:"";}
function renderCampaigns(items){wb.data.campaigns=items;$("wb-campaign-list").innerHTML=wbRows(items,item=>`<article class="library-row"><div><h3>${escapeHtml(item.name)}</h3><p>Revision ${escapeHtml(item.revision)} · ${escapeHtml(item.state.campaign.channels.map(platform=>wbPlatformNames[platform]).join(", "))} ${badge(item.status,item.status==="published"?"completed":"")}</p>${item.validation&&!item.validation.passed?'<p class="form-error">Content or account checks need attention.</p>':""}</div><div class="card-actions"><button class="secondary" data-wb-campaign-view="${escapeHtml(item.id)}">Review</button>${["draft","approved","rejected"].includes(item.status)?`<button class="secondary" data-wb-campaign-edit="${escapeHtml(item.id)}">Edit</button><button class="secondary" data-wb-campaign-action="validate" data-id="${escapeHtml(item.id)}">Validate</button>`:""}${item.status==="draft"&&item.validation?.passed?`<button data-wb-campaign-action="approve" data-id="${escapeHtml(item.id)}">Approve revision</button>`:""}${item.status==="approved"?`<button data-wb-campaign-action="publish-review" data-id="${escapeHtml(item.id)}">Review publishing</button><button class="secondary" data-wb-campaign-action="reject" data-id="${escapeHtml(item.id)}">Reject</button>`:""}</div></article>`,"Create a draft, then validate its content and publishing-account setup.");}
function campaignReview(item,publish=false){return `<p>Revision ${escapeHtml(item.revision)} · ${escapeHtml(item.name)}</p>${item.linkedin_target?`<p>LinkedIn: <strong>${escapeHtml(linkedinLabel(item.linkedin_target))}</strong></p>`:''}${item.source_run_id?`<p>Saved workflow run: ${escapeHtml(item.source_run_id)}</p>`:''}${item.state.content_bundle.platforms.map(channel=>`<article class="wb-review-channel"><h3>${escapeHtml(wbPlatformNames[channel.platform])}</h3><pre class="workbench-output">${escapeHtml(channel.copy)}</pre><p>${escapeHtml(channel.metadata.link_url||"")}</p>${channel.media_refs.map(url=>`<p>${escapeHtml(url)}</p>`).join("")}</article>`).join("")}${item.validation?`<h3>Validation of revision ${escapeHtml(item.validation.revision)}</h3><pre class="workbench-output">${escapeHtml(JSON.stringify(item.validation,null,2))}</pre>`:""}${item.state.publish_results.length?`<h3>Recorded outcomes</h3><pre class="workbench-output">${escapeHtml(JSON.stringify(item.state.publish_results,null,2))}</pre>`:""}${publish==='approve'?`<form id="wb-approve-form" data-id="${escapeHtml(item.id)}" data-revision="${escapeHtml(item.revision)}" data-target="${escapeHtml(JSON.stringify(item.linkedin_target||null))}"><button type="submit">Approve this exact copy and destination</button></form>`:publish?`<form id="wb-publish-form" data-id="${escapeHtml(item.id)}" data-revision="${escapeHtml(item.revision)}" data-target="${escapeHtml(JSON.stringify(item.linkedin_target||null))}"><label class="check-label"><input name="confirm" type="checkbox" required> Publish this approved revision to these configured accounts</label><p class="workspace-scope">This sends live posts. Uncertain outcomes are retained for manual review and are not retried automatically.</p><button type="submit">Publish approved revision</button></form>`:""}`;}
function renderAnalytics(data){$("wb-analytics-summary").innerHTML=`<dl class="workspace-statistics"><div><dt>Runs</dt><dd>${escapeHtml(data.run_count)}</dd></div><div><dt>Completed</dt><dd>${escapeHtml(data.statuses.completed||0)}</dd></div><div><dt>Failed / interrupted</dt><dd>${escapeHtml((data.statuses.failed||0)+(data.statuses.interrupted||0))}</dd></div></dl><p class="workspace-scope">Source: ${escapeHtml(data.source)} · ${data.events.length} recent metadata events shown.</p>${data.error?`<p class="form-error">${escapeHtml(data.error)}</p>`:""}`;$("wb-analytics-events").innerHTML=wbRows([...data.events].reverse(),event=>`<article class="activity-row"><div class="activity-copy"><h3>${escapeHtml(event.kind)} · ${escapeHtml(event.provider)}</h3><p>${escapeHtml(new Date(event.timestamp).toLocaleString())}${typeof event.duration_seconds==="number"?` · ${event.duration_seconds.toFixed(1)}s elapsed`:""}</p></div>${badge(event.status,event.status)}<button class="secondary" data-run="${escapeHtml(event.run_id)}">Details</button></article>`,"Execution metadata appears as tasks change status.");}
function renderTranscriptions(items){wb.data.transcription=items;$("wb-transcription-list").innerHTML=wbRows(items,item=>`<article class="library-row"><div><h3>${escapeHtml(item.filename)}</h3><p>${escapeHtml(item.text.slice(0,180))}</p></div><button class="secondary" data-wb-transcript="${escapeHtml(item.id)}">View transcript</button></article>`);}
function addDecisionOption(name="",description=""){const row=document.createElement("div");row.className="wb-decision-option";row.innerHTML=`<label>Option name<input class="wb-option-name" value="${escapeHtml(name)}" maxlength="64" required></label><label>Description<input class="wb-option-description" value="${escapeHtml(description)}" maxlength="1000" required></label><button type="button" class="secondary" data-wb-remove-option>Remove</button>`;$("wb-decision-options").appendChild(row);refreshDecisionDefaults();}
function refreshDecisionDefaults(){const selected=$("wb-decision-default").value;const names=[...document.querySelectorAll(".wb-option-name")].map(node=>node.value.trim()).filter(Boolean);$("wb-decision-default").innerHTML=names.map(name=>`<option value="${escapeHtml(name)}">${escapeHtml(name)}</option>`).join("");if(names.includes(selected))$("wb-decision-default").value=selected;}
function showTypedDecision(item){
  const result=item.result||{},answers=result.answers||{};
  const branch=result.routed_branch||(result.escalated?result.selected_branch:"")||"None";
  const percent=value=>Number.isFinite(value)?`${(value*100).toFixed(0)}%`:"Unknown";
  const rows=Object.entries(answers).map(([name,answer])=>{
    const value=typeof answer.value==="boolean"?(answer.value?"Yes":"No"):answer.choice??answer.score??"Unknown";
    return `<section class="library-row"><div><h3>${escapeHtml(name)}</h3><p>Answer: ${escapeHtml(value)}</p>${typeof answer.value==="boolean"?`<p>Probability of yes: ${percent(answer.probability)}</p>`:`<p>Confidence: ${percent(answer.confidence)}</p>`}${answer.legend?`<p>Levels: ${escapeHtml(Object.values(answer.legend).join(" → "))}</p>`:""}${answer.probabilities?`<details><summary>Probability details</summary><pre class="workbench-output">${escapeHtml(JSON.stringify(answer.probabilities,null,2))}</pre></details>`:""}</div></section>`;
  }).join("");
  showDetail("Typed decision",`<p>${result.escalated?"Sent for review":"Recorded"} · Branch: ${escapeHtml(branch)}</p><p>Model: ${escapeHtml(item.provider_metadata?.model||item.model||"Unknown")}</p>${result.provider_error?`<p>Provider error: ${escapeHtml(result.provider_error)}</p>`:""}${rows||"<p>No answers were returned.</p>"}`);
}
function renderDecisions(items){
  wb.data.decisions=items;
  $("wb-decision-list").innerHTML=wbRows(items,item=>{
    if(item.format==="nexus-typed-decision/v1"){
      const result=item.result||{},answers=result.answers||{},route=result.routed_branch||(result.escalated?result.selected_branch:"")||"No branch selected";
      const confidence=answers[item.route_on]?.confidence;
      return `<article class="library-row"><div><h3>${escapeHtml(route)} ${badge(result.escalated?"Sent for review":"Recorded",result.escalated?"":"ready")}</h3><p>${Object.keys(answers).length} questions · ${escapeHtml(item.backend)} · ${escapeHtml(item.provider_metadata?.model||item.model)}</p>${Number.isFinite(confidence)?`<p>Routing confidence ${confidence.toFixed(2)}</p>`:""}${result.provider_error?`<p>Provider error: ${escapeHtml(result.provider_error)}</p>`:""}</div><div class="card-actions"><button class="secondary" data-wb-decision-view="${escapeHtml(item.id)}">Details</button></div></article>`;
    }
    const confidence=Number.isFinite(item.confidence)?item.confidence.toFixed(2):"Unknown",threshold=Number.isFinite(item.threshold)?item.threshold.toFixed(2):"Unknown";
    return `<article class="library-row"><div><h3>${escapeHtml(item.choice)} ${badge(item.accepted?"Accepted":"Fallback",item.accepted?"ready":"")}</h3><p>Reported confidence ${escapeHtml(confidence)} · threshold ${threshold}</p><p>${escapeHtml(item.reason)}</p></div><div class="card-actions"><button class="secondary" data-wb-decision-view="${escapeHtml(item.id)}">Details</button>${state.agents.some(agent=>agent.id===item.choice)?`<button data-wb-route="${escapeHtml(item.id)}">Run chosen agent</button>`:""}</div></article>`;
  });
}
function renderControls(data){wb.controlsRevision=data.revision;const form=$("wb-controls-form");for(const name of ["max_prompt_chars","summary_max_chars","cooldown_seconds"])form.elements[name].value=data[name];form.elements.prompt_budget_enabled.checked=data.prompt_budget_enabled;if(form.elements.fallback_providers)form.elements.fallback_providers.value=(data.fallback_providers||[]).join(", ");$("wb-cooldown-status").textContent=`${data.active_cooldowns} active matching-task cooldowns. Settings apply to your own runs.`;}
// Use the browser's existing session. Never read response bodies or credentials.
async function checkPrivateResponses(request=fetch){
  const items=[];
  for(const [name,path] of [["Workspace","/api/bootstrap"],["Approval inbox","/api/workbench/inbox"]]){
    const controller=new AbortController(),timer=setTimeout(()=>controller.abort(),8000);
    try{
      const response=await request(path,{method:"GET",credentials:"same-origin",mode:"same-origin",redirect:"error",cache:"no-store",signal:controller.signal});
      const checks={access:response.status===200&&!response.redirected,json:(response.headers.get("Content-Type")||"").split(";")[0].trim().toLowerCase()==="application/json",privateCaching:(response.headers.get("Cache-Control")||"").split(",").some(value=>value.trim().toLowerCase()==="no-store")};
      items.push({name,path,status:response.status,checks,passed:Object.values(checks).every(Boolean)});
      // Release unread private content without retaining it in the result.
      try{await response.body?.cancel();}catch{}
    }catch{
      items.push({name,path,status:null,checks:{access:false,json:false,privateCaching:false},passed:false});
    }finally{clearTimeout(timer);}
  }
  return {format:"nexus-studio-browser-connection/v1",checked_at:new Date().toISOString(),passed:items.every(item=>item.passed),items};
}
async function runBrowserConnectionCheck(){
  if(wb.connectionBusy||!canRetryContainerCleanup())return;
  const button=$("check-browser-connection"),result=$("browser-connection-result");
  wb.connectionBusy=true;button.disabled=true;button.textContent="Checking connection…";
  result.hidden=false;result.textContent="Checking this browser’s private access…";result.setAttribute("aria-busy","true");
  try{
    const report=await checkPrivateResponses();
    const labels={access:"Signed-in access",json:"JSON response",privateCaching:"Private caching"};
    result.innerHTML=`<p><strong>${report.passed?"Private connection checks passed.":"Some connection checks need attention."}</strong></p><ul class="cleanup-results">${report.items.map(item=>`<li><strong>${escapeHtml(item.name)}</strong><p>${escapeHtml(Object.entries(item.checks).map(([key,passed])=>`${labels[key]}: ${passed?"passed":"failed"}`).join(" · "))}</p></li>`).join("")}</ul><p class="workspace-scope">Checks this browser’s current access and response headers. New login, physical devices and recovery need separate checks.</p>`;
  }catch{result.textContent="Could not check the connection. Sign in or check the server, then try again.";}
  finally{wb.connectionBusy=false;button.disabled=false;button.textContent="Check private connection";result.setAttribute("aria-busy","false");}
}
function canRetryContainerCleanup(){return Boolean(state.ready)&&(state.mode!=="team"||state.user?.role==="owner");}
function renderDeploymentReadiness(data){
  $("browser-connection-check").hidden=!canRetryContainerCleanup();
  $("deployment-checks").innerHTML=data.items.map(item=>`<article class="library-row"><div><h3>${escapeHtml(item.name)}</h3><p>${escapeHtml(item.detail)}</p></div>${badge(({needs_setup:"Needs setup",not_verified:"Not verified",checked:"Checked",configured:"Configured",failed:"Failed"})[item.status]||"Needs review",item.status==="checked"?"ready":item.status==="failed"?"failed":"")}</article>`).join("");
  wb.cleanupAvailable=data.analysis_cleanup?.available===true;
  $("container-cleanup").hidden=!canRetryContainerCleanup()||!data.analysis_cleanup;
  $("retry-container-cleanup").disabled=wb.cleanupBusy||!wb.cleanupAvailable;
}
function renderContainerCleanupResult(report){
  const descriptions={
    removed:["Removed","The owned container is gone and its saved record is resolved."],
    owner_active:["Worker active","Its owner is still running. Cleanup left it alone."],
    other_host:["Another server","Run cleanup on the server that created this worker."],
    route_changed:["Docker connection changed","Restore the original Docker connection or ask the server administrator to review it."],
    ownership_mismatch:["Ownership needs review","The container does not match its saved ownership. Nothing was removed."],
    awaiting_creation:["Creation unconfirmed","The original creation request has no confirmed outcome. Its record stays saved for a later check."],
    invalid_record:["Saved record needs review","Ask the server administrator to inspect this record. Nothing was removed."],
    unconfirmed:["Cleanup unconfirmed","Docker could not confirm removal. Check its connection and try again when available."],
  };
  const items=report.items||[],removed=items.filter(item=>item.status==="removed").length;
  const summary=!items.length&&!report.pending?"No saved workers need cleanup.":`${removed} removed · ${report.pending} active or unresolved records remain.`;
  const remaining=report.pending-items.filter(item=>item.status!=="removed").length;
  $("container-cleanup-result").innerHTML=`<p class="cleanup-summary">${escapeHtml(summary)}</p>${items.length?`<ul class="cleanup-results">${items.map(item=>{const [title,detail]=descriptions[item.status]||["Needs review","No confirmed outcome is available. Its saved record remains unchanged."];return `<li><strong>${escapeHtml(title)}</strong><p>${escapeHtml(detail)}</p><code>${escapeHtml(item.name)}</code></li>`;}).join("")}</ul>`:""}${remaining>0?'<p>More records remain. Run cleanup again to check the next available records.</p>':""}`;
  $("container-cleanup-result").hidden=false;
}
async function retryContainerCleanup(){
  if(wb.cleanupBusy||!wb.cleanupAvailable||!canRetryContainerCleanup())return;
  const button=$("retry-container-cleanup"),result=$("container-cleanup-result");
  wb.cleanupBusy=true;button.disabled=true;button.textContent="Checking workers…";
  result.hidden=false;result.textContent="Checking saved worker records…";result.setAttribute("aria-busy","true");
  try{
    const report=await api("/api/workbench/readiness/cleanup",{});
    renderContainerCleanupResult(report);
    try{renderDeploymentReadiness(await api("/api/workbench/readiness"));}
    catch(error){$("wb-error").textContent="Cleanup results are shown below. Refresh Deployment checks to update the server status.";}
  }catch(error){
    result.textContent=error.retryable&&!error.status?"No cleanup confirmation received. Refresh Deployment checks before trying again.":error.message;
    if(error.status===401||error.status===403){wb.cleanupAvailable=false;$("container-cleanup").hidden=true;wbError(error);}
  }finally{
    wb.cleanupBusy=false;button.textContent="Retry container cleanup";
    button.disabled=!wb.cleanupAvailable||!canRetryContainerCleanup();result.setAttribute("aria-busy","false");
  }
}
async function refreshWorkbench(){if(view()!=="workbench")return;const area=location.hash.split("/")[1]||wb.area;wb.area=wb.areas.includes(area)?area:"memory";document.querySelectorAll("[data-wb-panel]").forEach(panel=>panel.hidden=panel.dataset.wbPanel!==wb.area);document.querySelectorAll(".workbench-tabs [data-wb-area]").forEach(button=>button.setAttribute("aria-pressed",String(button.dataset.wbArea===wb.area)));$("wb-error").textContent="";wbAgentChoices();try{const route=wb.area==="transcription"?"transcriptions":wb.area;const query=route==="analytics"?`?hours=${$("wb-analytics-hours").value}`:"";const data=await api(route==="openclaw"?"/api/studio/openclaw":`/api/workbench/${route}${query}`);if(wb.area!==area&&area)return;if(route==="readiness"){renderDeploymentReadiness(data);}else if(route==="memory"){wb.data.memory=data.items;renderMemory();const sources=await api("/api/workbench/memorysources");$("wb-memory-sources").innerHTML=wbRows(sources.items,source=>`<button class="secondary" data-memory-source="${escapeHtml(source.id)}">Browse ${escapeHtml(source.name)}</button>`,"No legacy source is mapped to your account.");}else if(route==="checkpoints")renderCheckpoints(data);else if(route==="agents")$("wb-peers-list").innerHTML=wbRows(data.peers,item=>`<article class="library-row"><div><h3>${escapeHtml(item.agent_id||item.name)}</h3><p>${escapeHtml(item.description)} · ${escapeHtml(item.provider||"peer provider")} · ${escapeHtml(new Date(item.last_seen*1000).toLocaleTimeString())}</p></div>${badge(item.state,item.state==="running"?"running":"")}</article>`,"No recent peer announcements. Saved agents above are available for delegation.");else if(route==="campaigns"){wb.data.linkedinTargets=data.linkedin_targets||[];refreshLinkedInOptions();renderCampaigns(data.items);}else if(route==="analytics")renderAnalytics(data);else if(route==="transcriptions")renderTranscriptions(data.items);else if(route==="decisions"){renderDecisions(data.items);await refreshDecisionPresets();}else if(route==="storage")$("wb-storage-list").innerHTML=wbRows(data.profiles,item=>`<article class="library-row"><div><h3>${escapeHtml(item.name)} ${item.id===data.active?badge("Active","ready"):""}</h3><p>${escapeHtml(item.kind)} · ${escapeHtml(item.bucket)}</p></div><div class="card-actions"><button class="secondary" data-storage-test="${escapeHtml(item.id)}">Test with a temporary object</button><button data-storage-activate="${escapeHtml(item.id)}" ${item.id===data.active?"disabled":""}>Use for new files</button></div></article>`);else if(route==="controls"){renderControls(data);renderSpend(await api("/api/workbench/spendlimits"));renderRetention(await api("/api/workbench/retention"));renderAlerts(await api("/api/workbench/runalerts"));await refreshTokens();await refreshEffects();renderUsage(await api("/api/workbench/usage?days=30"));}else if(route==="router")renderRouter(data);else if(route==="openclaw")renderOpenClaw(data);}catch(error){wbError(error);}}
document.addEventListener("click",async event=>{const button=event.target.closest("button");if(!button)return;try{
 if(button.dataset.wbArea){const mapping={budgets:"controls"};openWorkbench(mapping[button.dataset.wbArea]||button.dataset.wbArea);}
 if(button.id==="wb-refresh")await refreshWorkbench();
 if(button.id==="check-browser-connection")return await runBrowserConnectionCheck();
 if(button.id==="retry-container-cleanup")return await retryContainerCleanup();
 if(button.dataset.wbMemoryView){const item=await api(`/api/workbench/memory/${encodeURIComponent(button.dataset.wbMemoryView)}`);showDetail(item.title,item.messages.map(message=>`<article class="wb-review-channel"><h3>${escapeHtml(message.role)}</h3><pre class="workbench-output">${escapeHtml(message.content)}</pre></article>`).join(""));}
 if(button.dataset.wbMemoryEdit){const item=wb.data.memory.find(item=>item.id===button.dataset.wbMemoryEdit);showDetail("Conversation settings",`<form id="wb-memory-form" data-id="${escapeHtml(item.id)}"><label>Name<input name="title" value="${escapeHtml(item.title)}" maxlength="200" required></label><label class="check-label"><input name="archived" type="checkbox" ${item.archived?"checked":""}> Archive this conversation</label><button type="submit">Save conversation</button></form>`);}
 if(button.dataset.wbCapture){await api(`/api/workbench/checkpoints/${encodeURIComponent(button.dataset.wbCapture)}/capture`,{});await refreshWorkbench();await showCheckpoint(button.dataset.wbCapture);}
 if(button.dataset.wbCheckpoint)await showCheckpoint(button.dataset.wbCheckpoint);
 if(button.dataset.wbResume){const item=wb.checkpoint;const run=await api(`/api/workbench/checkpoints/${encodeURIComponent(item.id)}/resume`,{digest:item.digest,...(button.dataset.wbResume!=="retry"?{decision:button.dataset.wbResume}:{})});await wbRun(run);}
 if(button.id==="wb-add-channel")addChannel($("wb-add-platform").value);
 if(button.hasAttribute("data-wb-remove-channel"))button.closest(".wb-channel").remove();
 if(button.id==="wb-campaign-new")newCampaign();
 if(button.dataset.wbCampaignEdit)newCampaign(wb.data.campaigns.find(item=>item.id===button.dataset.wbCampaignEdit));
 if(button.dataset.wbCampaignView){const item=wb.data.campaigns.find(item=>item.id===button.dataset.wbCampaignView);showDetail(item.name,campaignReview(item));}
 if(button.dataset.wbCampaignAction){const item=wb.data.campaigns.find(item=>item.id===button.dataset.id),action=button.dataset.wbCampaignAction;if(action==="publish-review")showDetail("Review live publishing",campaignReview(item,true));else if(action==='approve'&&item.linkedin_target)showDetail('Review LinkedIn destination and copy',campaignReview(item,'approve'));else{const result=await api(`/api/workbench/campaigns/${encodeURIComponent(item.id)}/${action}`,{revision:item.revision});if(action==="validate")await wbRun(result);else await refreshWorkbench();}}
 if(button.dataset.wbTranscript){const item=wb.data.transcription.find(item=>item.id===button.dataset.wbTranscript);showDetail(item.filename,`<pre class="workbench-output">${escapeHtml(item.text)}</pre><p>${escapeHtml(item.language||"Language not reported")}${escapeHtml(item.duration_seconds?` · ${item.duration_seconds}s`:"")}</p>${(item.segments||[]).map(segment=>`<p>${segment.start.toFixed(1)}-${segment.end.toFixed(1)}s · ${escapeHtml(segment.text)}</p>`).join("")}<button data-wb-use-transcript="${escapeHtml(item.id)}">Use in a conversation</button>`);}
 if(button.dataset.wbUseTranscript){const item=wb.data.transcription.find(item=>item.id===button.dataset.wbUseTranscript);$("detail").close();newChat();$("chat-task").value=item.text;}
 if(button.id==="wb-add-option"){if(document.querySelectorAll(".wb-decision-option").length>=12)throw new Error("At most twelve options.");addDecisionOption();}
 if(button.hasAttribute("data-wb-remove-option")){button.closest(".wb-decision-option").remove();refreshDecisionDefaults();}
 if(button.dataset.wbDecisionView){const item=wb.data.decisions.find(item=>item.id===button.dataset.wbDecisionView);if(item.format==="nexus-typed-decision/v1"){showTypedDecision(item);return;}showDetail("Typed decision",`${typeof item.input==="string"?`<p>${escapeHtml(item.input)}</p>`:""}<pre class="workbench-output">${escapeHtml(JSON.stringify(item,null,2))}</pre>`);}
 if(button.dataset.wbRoute){const item=wb.data.decisions.find(item=>item.id===button.dataset.wbRoute);await wbRun(await api("/api/runs",{task:item.input,agent_id:item.choice}));}
 if(button.dataset.tokenRevoke){if(!confirm("Revoke this token? Anything using it stops working."))return;await api(`/api/workbench/apitokens/${encodeURIComponent(button.dataset.tokenRevoke)}/revoke`,{});$("wb-token-new").textContent="";await refreshTokens();}
 if(button.id==="wb-spend-override"){await api("/api/workbench/spendlimits/override",{enabled:!wb.spend.override});await refreshWorkbench();}
 if(button.id==="wb-reset-cooldowns"){await api("/api/workbench/controls/reset",{});await refreshWorkbench();}
}catch(error){wbError(error);notify(error.message);}});
document.addEventListener("input",event=>{if(event.target.classList.contains("wb-option-name"))refreshDecisionDefaults();});
$("wb-memory-search").addEventListener("input",renderMemory);$("wb-memory-archived").addEventListener("change",renderMemory);$("wb-analytics-hours").addEventListener("change",refreshWorkbench);
function showCreatedTokenDialog(made,trigger){
  for(const existing of document.querySelectorAll(".token-reveal-dialog"))existing.remove();
  const token=String(made?.token||"");
  const name=String(made?.name||"API token");
  const role=String(made?.role||"viewer");
  const parsedExpiry=made?.expires_at?new Date(made.expires_at):null;
  const expiresText=parsedExpiry&&!Number.isNaN(parsedExpiry.getTime())?parsedExpiry.toLocaleDateString(undefined,{year:"numeric",month:"short",day:"numeric"}):"Not set";
  const dialog=document.createElement("dialog");
  dialog.className="token-reveal-dialog";
  dialog.setAttribute("aria-labelledby","token-reveal-title");
  dialog.setAttribute("aria-describedby","token-reveal-warning");
  dialog.innerHTML=`<div class="token-reveal-head"><h2 id="token-reveal-title">API token created</h2><button type="button" class="quiet close-dialog" aria-label="Close token dialog">&times;</button></div><p id="token-reveal-warning" class="token-reveal-warning">Copy this token now and store it safely. For security, it will not be shown again after you close this dialog.</p><dl class="token-reveal-meta"><div><dt>Name</dt><dd>${escapeHtml(name)}</dd></div><div><dt>Role</dt><dd>${escapeHtml(role)}</dd></div><div><dt>Expires</dt><dd>${escapeHtml(expiresText)}</dd></div></dl><div class="token-reveal-box"><code class="token-reveal-value" tabindex="0"></code><button type="button" class="token-copy-btn">Copy token</button></div><p class="token-copy-status" role="status" aria-live="polite"></p><p class="field-help token-reveal-hint">Send as <code>Authorization: Bearer &lt;token&gt;</code> in API, A2A, or MCP requests.</p><footer class="token-reveal-actions"><button type="button" class="secondary" data-token-done>Done</button></footer>`;
  const code=dialog.querySelector(".token-reveal-value");
  const copyBtn=dialog.querySelector(".token-copy-btn");
  const status=dialog.querySelector(".token-copy-status");
  code.textContent=token;
  let resetTimer=null;
  copyBtn.onclick=async()=>{
    if(resetTimer){clearTimeout(resetTimer);resetTimer=null;}
    try{
      if(!navigator.clipboard?.writeText)throw new Error("Clipboard unavailable");
      await navigator.clipboard.writeText(token);
      copyBtn.textContent="Copied";
      status.classList.remove("is-fallback");
      status.textContent="Token copied to clipboard.";
    }catch{
      const sel=window.getSelection?.();
      if(sel){
        if(typeof sel.selectAllChildren==="function")sel.selectAllChildren(code);
        else{const range=document.createRange();range.selectNodeContents(code);sel.removeAllRanges();sel.addRange(range);}
      }
      copyBtn.textContent="Token selected";
      status.classList.add("is-fallback");
      status.textContent="Clipboard access was blocked. Token is selected; press Ctrl+C or Cmd+C to copy.";
    }
    resetTimer=setTimeout(()=>{copyBtn.textContent="Copy token";resetTimer=null;},2200);
  };
  dialog.querySelector(".close-dialog").onclick=()=>dialog.close();
  dialog.querySelector("[data-token-done]").onclick=()=>dialog.close();
  dialog.onclose=()=>{
    if(resetTimer){clearTimeout(resetTimer);resetTimer=null;}
    code.textContent="";
    dialog.remove();
    if(trigger&&trigger.isConnected)trigger.focus();
  };
  document.body.append(dialog);
  dialog.showModal();
  copyBtn.focus();
  return dialog;
}
document.addEventListener("submit",async event=>{const form=event.target;if(!form.id.startsWith("wb-"))return;event.preventDefault();const button=form.querySelector('button[type="submit"]')||form.querySelector("button");if(button)button.disabled=true;$("wb-error").textContent="";try{const data=Object.fromEntries(new FormData(form));
 if(form.id==="wb-memory-import-form"){const file=new FormData(form).get("export_file");if(!file?.size||file.size>900*1024)throw new Error("Choose a memory export no larger than 900 KiB.");await api("/api/workbench/memory/import",{document:JSON.parse(await file.text())});await refreshSessions();await refreshWorkbench();}
 if(form.id==="wb-memory-form"){await api(`/api/workbench/memory/${encodeURIComponent(form.dataset.id)}/edit`,{title:data.title,archived:new FormData(form).has("archived")});$("detail").close();await refreshSessions();await refreshWorkbench();}
 if(form.id==="wb-delegate-form"){data.agent_ids=[...$("wb-delegate-agents").selectedOptions].map(option=>option.value);await wbRun(await api("/api/workbench/agents/delegate",data));}
 if(form.id==='wb-approve-form'){
  await api(`/api/workbench/campaigns/${encodeURIComponent(form.dataset.id)}/approve`,{revision:Number(form.dataset.revision),linkedin_target:JSON.parse(form.dataset.target)});
  form.remove();await refreshWorkbench();
 }
 if(form.id==="wb-campaign-form"){data.channels={};const choice=form.querySelector('.wb-linkedin-target');if(choice?.value){const t=JSON.parse(choice.value);if(t.kind==="member")data.linkedin_member=true;else data.workflow_id=t.workflow_id;data.linkedin_urn=t.urn;}const source=form.querySelector('.wb-linkedin-run')?.value.trim();if(source)data.source_run_id=source;for(const row of document.querySelectorAll(".wb-channel")){const metadata={};const link=row.querySelector(".wb-post-link").value.trim();if(link)metadata.link_url=link;if(row.querySelector(".wb-thread"))metadata.thread_mode=row.querySelector(".wb-thread").checked;data.channels[row.dataset.platform]={content:row.querySelector(".wb-post-copy").value,metadata,media_urls:row.querySelector(".wb-post-media").value.split("\n").map(value=>value.trim()).filter(Boolean)};}if(wb.campaign){data.id=wb.campaign.id;data.revision=wb.campaign.revision;}await api("/api/workbench/campaigns/save",data);newCampaign();await refreshWorkbench();}
 if(form.id==="wb-publish-form"){const run=await api(`/api/workbench/campaigns/${encodeURIComponent(form.dataset.id)}/publish`,{revision:Number(form.dataset.revision),confirm_publish:new FormData(form).has("confirm"),linkedin_target:JSON.parse(form.dataset.target)});await wbRun(run);}
 if(form.id==="wb-transcription-form"){const file=new FormData(form).get("audio");if(!file||!file.size||file.size>4*1024*1024)throw new Error("Choose nonempty audio no larger than 4 MiB.");const encoded=await new Promise((resolve,reject)=>{const reader=new FileReader();reader.onload=()=>resolve(String(reader.result).split(",")[1]);reader.onerror=()=>reject(new Error("Could not read audio."));reader.readAsDataURL(file);});await wbRun(await api("/api/workbench/transcriptions",{filename:file.name,content_base64:encoded,language:data.language}));}
 if(form.id==="wb-decision-form"){data.options={};for(const row of document.querySelectorAll(".wb-decision-option")){const name=row.querySelector(".wb-option-name").value.trim();if(name in data.options)throw new Error("Option names must be distinct.");data.options[name]=row.querySelector(".wb-option-description").value;}data.threshold=Number(data.threshold);await wbRun(await api("/api/workbench/decisions",data));}
 if(form.id==="wb-storage-form"){data.options=JSON.parse(data.options);await api("/api/workbench/storage/save",data);form.reset();await refreshWorkbench();}
 if(form.id==="wb-token-form"){const made=await api("/api/workbench/apitokens/create",{name:form.elements.name.value,role:form.elements.role.value,expires_days:Number(form.elements.expires_days.value)});form.reset();$("wb-token-new").textContent=`Created API token "${made.name}" (${made.role}). It is shown once in the dialog.`;showCreatedTokenDialog(made,button);await refreshTokens();}
 if(form.id==="wb-retention-form"){await submitRetention(form,event.submitter?.value);}
 if(form.id==="wb-alerts-form"){await submitAlerts(form,event.submitter?.value);}
 if(form.id==="wb-spend-form"){const usd=name=>form.elements[name].value===""?null:Number(form.elements[name].value);await api("/api/workbench/spendlimits/save",{revision:wb.spend.revision,monthly_usd:usd("monthly_usd"),warn_percent:Number(form.elements.warn_percent.value),account_usd:wb.spend.account?usd("account_usd"):null,accounts:wb.spend.accounts||{}});await refreshWorkbench();}
 if(form.id==="wb-controls-form"){for(const name of ["max_prompt_chars","summary_max_chars","cooldown_seconds"])data[name]=Number(data[name]);data.prompt_budget_enabled=new FormData(form).has("prompt_budget_enabled");data.fallback_providers=String(data.fallback_providers||"").split(/[\s,]+/).filter(Boolean);data.revision=wb.controlsRevision;await api("/api/workbench/controls/save",data);await refreshWorkbench();}
 if(form.id==="wb-budget-preview"){const result=await api("/api/workbench/controls/preview",{text:data.text});$("wb-budget-result").textContent=`${result.original_chars} → ${result.final_chars} characters · summarized ${result.summarized} · truncated ${result.truncated}\n\n${result.text}`;}
}catch(error){wbError(error);notify(error.message);}finally{if(button)button.disabled=false;}});
window.addEventListener("hashchange",()=>{if(view()==="workbench")refreshWorkbench();});
function initializeWorkbench(){newCampaign();addDecisionOption("research","Research and gather evidence");addDecisionOption("review","Check the proposed answer");wbAgentChoices();refreshDecisionPresets();if(view()==="workbench")refreshWorkbench();}
if(state.ready)initializeWorkbench();else window.addEventListener("studio-ready",initializeWorkbench,{once:true});

async function externalInputFields(){
  const items=(await api("/api/catalog/artifacts")).items.filter(item=>!state.user||item.owner_id===state.user.nexus_id);
  return `<details><summary>Files and structured input</summary><label>Existing files<select name="artifact_ids" multiple size="4">${items.map(item=>`<option value="${escapeHtml(item.id)}" data-size="${Number(item.data.size)||0}">${escapeHtml(item.name)} · revision ${escapeHtml(item.revision)}</option>`).join("")}</select></label><label>Upload files<input type="file" name="external_files" multiple></label><p>Choose up to five files, 16 MiB combined. Selected files and JSON are sent to this external service. Returned files stay in your private artifact library.</p><label>Structured input (optional JSON)<textarea name="external_input" rows="3" placeholder='{"question":"Review this evidence"}'></textarea></label></details><p class="form-error" role="alert" data-external-error></p>`;
}
async function externalFormPayload(form){
  const data=new FormData(form),raw=String(data.get("external_input")||"").trim(),payload={task:data.get("task")};
  if(raw)payload.external_input=JSON.parse(raw);
  if(form.elements.external_callbacks)payload.external_callbacks=form.elements.external_callbacks.checked;
  const selected=Array.from(form.elements.artifact_ids.selectedOptions),files=Array.from(form.elements.external_files.files||[]);
  if(selected.length+files.length>5)throw new Error("Choose up to five files.");
  if(files.some(file=>file.size>16*1024*1024)||files.reduce((sum,file)=>sum+file.size,selected.reduce((sum,item)=>sum+(Number(item.dataset.size)||0),0))>16*1024*1024)throw new Error("Selected files must total no more than 16 MiB.");
  payload.artifact_ids=selected.map(item=>item.value);
  for(const file of files)payload.artifact_ids.push((await uploadArtifact(file)).id);
  return payload;
}
document.addEventListener("click",async event=>{const button=event.target.closest("button");if(!button)return;try{if(button.dataset.externalDiscover){const card=await api(`/api/workbench/externalagents/${encodeURIComponent(button.dataset.externalDiscover)}/discover`,{});showDetail("External agent capabilities",`<h3>${escapeHtml(card.name)}</h3><p>${escapeHtml(card.description)}</p><p>${escapeHtml(card.protocol_version)} · ${escapeHtml(card.transport)}</p><p>Input formats: ${escapeHtml((card.input_modes||["text/plain"]).join(", "))}</p><pre class="workbench-output">${escapeHtml(JSON.stringify(card.skills,null,2))}</pre>`);}if(button.dataset.externalRun){const item=library.items.find(item=>item.id===button.dataset.externalRun),fields=await externalInputFields();showDetail("Run external agent",`<p>Your task and selected files/JSON are sent to ${item.data.transport==="link"?"linked agent "+escapeHtml(item.data.agent)+" over its connection to Studio":escapeHtml(item.data.url)}.</p><form id="external-run-form" data-id="${escapeHtml(item.id)}"><label>Task<textarea name="task" required maxlength="16000"></textarea></label>${fields}${item.data.transport==="link"?"":`<label class="check-label"><input type="checkbox" name="external_callbacks"> Receive callback updates</label><p>Requires agent support and reachable Studio address. Notifications verify saved task status; credentials expire after 24 hours.</p>`}<button type="submit">Send task to external agent</button></form>`);}}catch(error){notify(error.message);}});
document.addEventListener("submit",async event=>{if(event.target.id!=="external-run-form")return;event.preventDefault();const form=event.target,button=form.querySelector('[type="submit"]');if(button.disabled)return;button.disabled=true;try{const payload=await externalFormPayload(form);await wbRun(await api("/api/runs",{kind:"external",external_agent_id:form.dataset.id,...payload}));}catch(error){form.querySelector("[data-external-error]").textContent=error.message;}finally{button.disabled=false;}});

document.addEventListener("click",async event=>{const button=event.target.closest("button");if(!button)return;try{if(button.dataset.remoteContinue){const fields=await externalInputFields();showDetail("Continue remote task",`<p>Additional input and selected files/JSON are sent to the same external agent and task.</p><form id="remote-continue-form" data-id="${escapeHtml(button.dataset.remoteContinue)}"><label>Additional input<textarea name="task" maxlength="16000" required></textarea></label>${fields}<button type="submit">Send additional input</button></form>`);}if(button.dataset.remoteCancel){await api(`/api/workbench/externalagents/${encodeURIComponent(button.dataset.remoteCancel)}/cancel`,{});await refreshOperationResults();}}catch(error){notify(error.message);}});
document.addEventListener("submit",async event=>{if(event.target.id!=="remote-continue-form")return;event.preventDefault();const form=event.target,button=form.querySelector('[type="submit"]');if(button.disabled)return;button.disabled=true;try{await wbRun(await api(`/api/workbench/externalagents/${encodeURIComponent(form.dataset.id)}/continue`,await externalFormPayload(form)));await refreshOperationResults();}catch(error){form.querySelector("[data-external-error]").textContent=error.message;}finally{button.disabled=false;}});

document.addEventListener("click",async event=>{const button=event.target.closest("button");if(!button)return;try{if(button.dataset.storageTest){await api(`/api/workbench/storage/${encodeURIComponent(button.dataset.storageTest)}/test`,{});notify("Storage write and read-back verified. Temporary test object removed.");await refreshWorkbench();}if(button.dataset.storageActivate){await api(`/api/workbench/storage/${encodeURIComponent(button.dataset.storageActivate)}/activate`,{});await refreshWorkbench();}}catch(error){notify(error.message);}});

document.addEventListener("click",async event=>{const button=event.target.closest("button");if(!button)return;try{if(button.dataset.memorySource){const id=button.dataset.memorySource;const chats=await api(`/api/workbench/memorysources/${encodeURIComponent(id)}`);showDetail("Legacy conversations",wbRows(chats.items,item=>`<article class="library-row"><h3>${escapeHtml(item.title)}</h3><button data-import-source="${escapeHtml(id)}" data-import-chat="${escapeHtml(item.id)}">Import this history</button></article>`));}if(button.dataset.importSource){await api(`/api/workbench/memorysources/${encodeURIComponent(button.dataset.importSource)}/${encodeURIComponent(button.dataset.importChat)}`,{});$("detail").close();await refreshSessions();await refreshWorkbench();}}catch(error){notify(error.message);}});

document.addEventListener("click",async event=>{const button=event.target.closest("[data-run-trace]");if(!button)return;try{const traces=await api(`/api/workbench/traces/${encodeURIComponent(button.dataset.runTrace)}`);showDetail("Execution trace",`<p>Provider, workflow and tool timing. Token counts appear only when reported by the provider. Prompt and output content are excluded.</p>${Object.entries(traces).map(([kind,items])=>`<h3>${escapeHtml(kind)}</h3>${items.length?items.map(item=>`<details><summary>${escapeHtml(item.provider||item.node_id||item.tool||item.status)} · ${escapeHtml(item.status||String(item.ok))}${escapeHtml(item.duration_seconds!==undefined?` · ${item.duration_seconds}s`:"")}</summary><pre class="workbench-output">${escapeHtml(JSON.stringify(item,null,2))}</pre></details>`).join(""):"<p>No recorded events in this category.</p>"}`).join("")}`);}catch(error){notify(error.message);}});

let definitionVersions=null;
async function showDefinitionVersions(kind,id){const data=await api(`/api/workbench/versions/${kind}/${encodeURIComponent(id)}`);definitionVersions={kind,id,...data};showDetail("Saved versions",`<p>Activating restores the reviewed definition file; it does not perform lifecycle activation. If the saved build is inactive, review and activate it in Quick Build before running. Queued runs retain their saved agent instructions. Existing connections keep their own settings.</p>${data.items.map(item=>`<details class="arc-capability"><summary>${escapeHtml(new Date(item.created_at).toLocaleString())} · ${escapeHtml(item.id.slice(0,12))} ${item.id===data.current_revision?badge("Current","ready"):""}</summary>${typeof revisionDiff==="function"?revisionDiff(data.items.find(v=>v.id===data.current_revision)?.document,item.document):""}<pre class="workbench-output">${escapeHtml(JSON.stringify(item.document,null,2))}</pre><button data-activate-definition="${escapeHtml(item.id)}" ${item.id===data.current_revision?"disabled":""}>Activate this version</button></details>`).join("")}`);}
async function refreshEffects(){const root=$("wb-effects");if(!root)return;const data=await api("/api/workbench/effects");root.innerHTML='<h2>External action review</h2><p>After an interrupted action, inspect the remote account before marking it completed or allowing one more attempt. Then resume its workflow checkpoint.</p>'+wbRows(data.items.filter(item=>item.status!=="completed"),item=>`<article class="library-row"><div><h3>${escapeHtml(item.connector_id)} · ${escapeHtml(item.action)}</h3><p>${escapeHtml(item.status)} · run ${escapeHtml(item.run_id)}</p></div><button class="secondary" data-review-effect="${escapeHtml(item.id)}">Review outcome</button></article>`,"No external actions need review.");}
document.addEventListener("click",async event=>{const button=event.target.closest("button");if(!button)return;try{
 if(button.dataset.versions)await showDefinitionVersions(button.dataset.kind,button.dataset.versions);
 if(button.dataset.activateDefinition){const selected=definitionVersions;const result=await api(`/api/workbench/versions/${selected.kind}/${encodeURIComponent(selected.id)}/activate`,{version:button.dataset.activateDefinition,revision:selected.current_revision});await refreshDefinitions();await showDefinitionVersions(selected.kind,selected.id);notify(result.warning||"Version activated for new runs.");}
 if(button.dataset.reviewEffect)showDetail("Review external action",`<p>Check the remote service first. Retrying may duplicate an action that already succeeded.</p><form id="effect-review-form" data-id="${escapeHtml(button.dataset.reviewEffect)}"><label>Observed outcome<select name="outcome"><option value="completed">Action completed remotely</option><option value="retry">Action did not happen; allow another attempt</option></select></label><label>Reviewed result<textarea name="output" required></textarea></label><label class="check-label"><input type="checkbox" name="confirm" required> I checked the remote outcome and confirm this decision</label><button type="submit">Save reviewed outcome</button><p id="effect-error" class="form-error"></p></form>`);
}catch(error){wbError(error);}});
document.addEventListener("submit",async event=>{const form=event.target;if(form.id!=="effect-review-form")return;event.preventDefault();try{const data=Object.fromEntries(new FormData(form));data.confirm=new FormData(form).has("confirm");await api(`/api/workbench/effects/${encodeURIComponent(form.dataset.id)}/resolve`,data);$("detail").close();await refreshEffects();}catch(error){$("effect-error").textContent=error.message;}});

async function remoteCallbackStatus(id){
 const status=await api(`/api/studio/external-runs/${encodeURIComponent(id)}/callbacks`);
 showDetail("Callback updates",`<p>Status: ${escapeHtml(status.status)}</p><p>Notifications trigger verified status reads. They never submit tasks or approve actions.</p>${status.expires_at?`<p>Expires: ${escapeHtml(new Date(status.expires_at*1000).toLocaleString())}</p>`:""}<button class="secondary" data-remote-callbacks="${escapeHtml(id)}">Refresh status</button>${status.enabled?`<button class="secondary" data-remote-callback-revoke="${escapeHtml(id)}">Revoke callback access</button>`:""}`);
}
document.addEventListener("click",async event=>{const button=event.target.closest("button");if(!button)return;try{if(button.dataset.remoteCallbacks)await remoteCallbackStatus(button.dataset.remoteCallbacks);if(button.dataset.remoteCallbackRevoke){await api(`/api/studio/external-runs/${encodeURIComponent(button.dataset.remoteCallbackRevoke)}/callbacks/revoke`,{});await remoteCallbackStatus(button.dataset.remoteCallbackRevoke);}}catch(error){notify(error.message);}});
document.addEventListener("change",event=>{
  if(event.target.id==="wb-decision-preset"){
    const chosen=decisionModels.find(m=>m.id===event.target.value);
    if(chosen){
      const form=$("wb-decision-form");
      if(form){
        if(form.elements.backend)form.elements.backend.value=chosen.data.backend;
        if(form.elements.model)form.elements.model.value=chosen.data.model;
      }
    }
  }
});
window.addEventListener("studio-resource-saved",event=>{
  if(event.detail?.kind==="decisionmodels"&&typeof refreshDecisionPresets==="function")refreshDecisionPresets();
});
document.addEventListener("input",event=>{const form=event.target.closest?.("#wb-retention-form");if(form)resetRetentionPreview(form);});
function wbCount(value){return Number.isFinite(value)?Number(value).toLocaleString():"n/a";}
function spendLine(label,scope){if(!scope||scope.limit_usd==null)return `${label}: $${scope?scope.spent_usd.toFixed(2):"0.00"} this month, no limit.`;const state={ok:"",warning:" Warning level reached.",reached:" Limit reached: new model calls are refused."}[scope.state]||"";return `${label}: $${scope.spent_usd.toFixed(2)} of $${scope.limit_usd.toFixed(2)} this month.${state}`;}
function renderSpend(data){wb.spend=data;const form=$("wb-spend-form"),lines=[spendLine("Workspace",data.workspace)];if(data.account)lines.push(spendLine("Your account",data.account));const unknown=data.workspace.unknown_calls;if(unknown)lines.push(`${wbCount(unknown)} calls this month have no tariff or token report; their cost is unknown and not counted.`);if(!data.priced)lines.push("No model router tariffs are available, so API spend cannot be priced.");if(data.override)lines.push("An owner lifted the limits for the rest of this month.");$("wb-spend-status").textContent=lines.join(" ");form.hidden=!data.can_edit;$("wb-spend-override").hidden=!data.can_edit;$("wb-spend-override").textContent=data.override?"Restore limits for this month":"Lift limits for this month";$("wb-spend-account").hidden=!data.account;form.elements.monthly_usd.value=data.workspace.limit_usd??"";form.elements.warn_percent.value=data.warn_percent;form.elements.account_usd.value=data.account_usd??"";}
async function refreshTokens(){const host=$("wb-tokens");if(!host)return;let data;try{data=await api("/api/workbench/apitokens");}catch{host.hidden=true;return;}host.hidden=!data.enabled;if(!data.enabled)return;const state=item=>item.revoked_at?"revoked":new Date(item.expires_at)<=new Date()?"expired":"active";$("wb-token-list").innerHTML=data.items.length?`<table class="data-table"><caption class="visually-hidden">API tokens</caption><thead><tr><th scope="col">Name</th><th scope="col">Role</th><th scope="col">Status</th><th scope="col">Expires</th><th scope="col">Last used</th><th scope="col"><span class="visually-hidden">Actions</span></th></tr></thead><tbody>${data.items.map(item=>`<tr><th scope="row">${escapeHtml(item.name)}</th><td>${escapeHtml(item.role)}</td><td>${state(item)}</td><td>${escapeHtml(item.expires_at.slice(0,10))}</td><td>${item.last_used_at?escapeHtml(item.last_used_at.slice(0,16).replace("T"," ")):"never"}</td><td>${state(item)==="active"?`<button class="secondary" data-token-revoke="${escapeHtml(item.id)}">Revoke</button>`:""}</td></tr>`).join("")}</tbody></table>`:'<p class="integration-empty">No API tokens yet.</p>';}
function renderAlerts(data){
  wb.alerts=data;
  const form=$("wb-alerts-form"),chosen=data.connections.find(item=>item.id===data.connector_id);
  const missing=data.connector_id&&!chosen;
  $("wb-alerts-status").textContent=missing?"The chosen connection is no longer available. Choose another one."
    :data.problem?data.problem
    :chosen?`Alerts go to ${chosen.name} (${chosen.service}).`
    :data.connections.length?"Alerts are off."
    :"Alerts are off. They need an enabled Telegram, Slack or Discord connection that may send messages. Set one up in Connectors, or edit a saved one and add send to its allowed actions.";
  form.elements.connector_id.innerHTML=`<option value="">No alerts</option>`+data.connections.map(item=>`<option value="${escapeHtml(item.id)}">${escapeHtml(item.name)} (${escapeHtml(item.service)})</option>`).join("");
  form.elements.connector_id.value=chosen?data.connector_id:"";
  form.querySelectorAll('[name="events"]').forEach(box=>{box.checked=data.events.includes(box.value);});
  form.elements.remind_hours.value=String(data.remind_hours);
  form.querySelector('[value="test"]').disabled=!chosen;
}
async function submitAlerts(form,action){
  if(action==="test"){await api("/api/workbench/runalerts/test",{});notify("Test alert sent.");return;}
  const events=[...form.querySelectorAll('[name="events"]')].filter(box=>box.checked).map(box=>box.value);
  renderAlerts(await api("/api/workbench/runalerts/save",{revision:wb.alerts.revision,connector_id:form.elements.connector_id.value,events,remind_hours:Number(form.elements.remind_hours.value)}));
  notify("Alerts saved.");
}
function retentionDays(form){return form.elements.days.value===""?null:Number(form.elements.days.value);}
function renderRetention(data){
  wb.retention=data;
  const form=$("wb-retention-form"),waiting=data.starts_at&&new Date(data.starts_at)>new Date();
  $("wb-retention-status").textContent=data.days===null?"All finished runs are kept.":`Finished runs are removed after ${wbCount(data.days)} days.${waiting?` The first removal is on ${new Date(data.starts_at).toLocaleDateString()} at the earliest.`:""}`;
  form.hidden=!data.can_edit;
  form.elements.days.value=data.days??"";
  $("wb-retention-preview").textContent="Preview a change before you save it.";
  form.querySelector('[value="save"]').disabled=true;
}
// Saving can delete runs, so it stays off until the owner has seen what this number removes.
function resetRetentionPreview(form){form.querySelector('[value="save"]').disabled=true;$("wb-retention-preview").textContent="Preview a change before you save it.";}
async function submitRetention(form,action){
  const days=retentionDays(form);
  if(action==="save"){renderRetention(await api("/api/workbench/retention/save",{revision:wb.retention.revision,days}));return;}
  const found=await api(`/api/workbench/retention/preview?days=${days??""}`);
  if(retentionDays(form)!==days)return;
  const kinds=Object.entries(found.kinds).map(([kind,number])=>`${wbCount(number)} ${kind}`).join(", ");
  $("wb-retention-preview").textContent=(days===null?"Every run is kept.":found.remove?`Saving removes ${wbCount(found.remove)} runs within the hour: ${kinds}. The oldest is from ${new Date(found.oldest).toLocaleDateString()}.`:"No run is old enough to be removed now.")+(found.still_used?` ${wbCount(found.still_used)} older runs stay because something still uses them.`:"");
  form.querySelector('[value="save"]').disabled=false;
}
function renderUsage(data){const host=$("wb-usage");if(!host)return;const providers=data.providers||[];host.innerHTML=providers.length?`<table class="data-table"><caption class="visually-hidden">Token use by provider</caption><thead><tr><th scope="col">Provider</th><th scope="col">Invocations</th><th scope="col">Tokens</th><th scope="col">Est. cost</th></tr></thead><tbody>${providers.map(row=>`<tr><th scope="row">${escapeHtml(providerName(row.provider))}</th><td>${wbCount(row.invocations)}</td><td>${row.reported?wbCount(row.total_tokens)+(row.reported<row.invocations?` <span class="muted">(${escapeHtml(row.invocations-row.reported)} not reported)</span>`:""):'<span class="muted">not reported</span>'}</td><td>${row.cost_source==="subscription"?'<span class="muted">subscription</span>':Number.isFinite(row.cost_usd)?"$"+Number(row.cost_usd).toFixed(4):'<span class="muted">no tariff</span>'}</td></tr>`).join("")}</tbody></table>`:'<p class="integration-empty">No runs in the last 30 days.</p>';}
function renderRouter(data){const host=$("wb-router");if(!host)return;if(!data.configured){host.innerHTML='<p class="integration-empty">No model router is configured. Add <code>"router": {"url": "http://127.0.0.1:7771", "allow_private": true}</code> to the Studio runtime configuration file, then restart Studio.</p>';return;}
  const failed=part=>part&&part.error?`<p class="form-error" role="alert">${escapeHtml(part.error)}</p>`:"";const d=data.diagnostics||{},cli=data.cli_status||{};const warnings=d.warnings||[];
  const providers=Object.entries(d.providers||{});const cooling=d.model_cooldowns||[];const usage=cli.usage_24h||[];
  host.innerHTML=`<p class="muted">${data.bundled?"Router built into this app · model list from when the app was built · ":""}${escapeHtml(data.url)}</p>${failed(d)}${d.error?"":warnings.length?`<div class="callout" role="note"><strong>${warnings.length} warning${warnings.length===1?"":"s"}</strong><ul>${warnings.map(w=>`<li>${escapeHtml(w)}</li>`).join("")}</ul></div>`:badge("No warnings","ready")}
  ${d.registry?`<p>Registry: ${wbCount(d.registry.authed_models)} of ${wbCount(d.registry.models)} models signed in · updated ${escapeHtml(d.registry.updated_at||"never")}. Classifier: ${d.classifier?.local_available?"local model ready":"heuristic fallback"}.${d.experiment?` Experiment ${escapeHtml(d.experiment.id)} (${escapeHtml((d.experiment.variants||[]).join(" vs "))}).`:""}</p>`:""}
  <h3>Providers</h3>${wbRows(providers,([name,p])=>`<article class="library-row"><div><h4>${escapeHtml(name)}</h4><p>health ${p.health_score==null?"unknown":escapeHtml(Number(p.health_score).toFixed(2))} · auth ${escapeHtml(p.auth||"unknown")} · quota ${escapeHtml(p.quota||"unknown")}${p.cooldown_until?` · cooling until ${escapeHtml(p.cooldown_until)}`:""}</p></div>${badge(p.enabled?"Enabled":"Off",p.enabled&&(p.health_score??1)>=0.3?"ready":"")}</article>`,"The router reports no providers.")}
  <h3>Recent routed runs</h3>${wbRows(data.decisions?.items||[],d=>`<p><a href="#activity">${escapeHtml(d.selected_model||"")}</a> · ${escapeHtml(d.task_type||"")} · ${d.outcome_success==null?"pending":d.outcome_success?"success":"failure"} · ${escapeHtml(String(d.source_tag||"").replace(/^studio:/,"run "))}</p>`,"No routed Studio runs yet.")}
  <h3>Model cooldowns</h3>${wbRows(cooling,c=>`<p>${escapeHtml(c.model)} on ${escapeHtml(c.scope)} until ${escapeHtml(c.cooldown_until)}</p>`,"No model is cooling down.")}
  <h3>Attached CLI sessions</h3>${failed(cli)}${cli.error?"":`<p>${wbCount((cli.active_session_pins||[]).length)} pinned sessions · ordering ${escapeHtml(cli.ordering||"static")}</p>${wbRows(usage,row=>`<p>${escapeHtml(row.target||"no upstream")}: ${wbCount(row.turns)} turns, ${wbCount(row.failed)} failed, ${wbCount(row.input_tokens)} in / ${wbCount(row.output_tokens)} out tokens (24h)</p>`,"No CLI traffic in the last 24 hours.")}${(cli.exports||[]).length?`<details><summary>Attach a local CLI</summary><pre>${escapeHtml(cli.exports.join("\n"))}</pre></details>`:""}`}`;}
function renderOpenClaw(data){const host=$("wb-openclaw");if(!host)return;const items=data.items||[];
  host.innerHTML=(data.uncertain_receipts?`<div class="callout" role="note">${wbCount(data.uncertain_receipts)} OpenClaw request${data.uncertain_receipts===1?"":"s"} did not confirm dispatch. Check Activity before the sender retries.</div>`:"")+wbRows(items,item=>`<article class="library-row"><div><h3>${escapeHtml(item.name)} ${badge(item.enabled?"Enabled":"Disabled",item.enabled&&item.token_configured?"ready":"")}</h3><p>${escapeHtml(item.channels.join(", ")||"no channels")} · ${wbCount(item.mapped_senders)} mapped senders · targets ${escapeHtml(item.targets.join(", ")||"none")}${item.token_configured?"":" · signing secret missing"}${escapeHtml(item.open_gates?` · ${wbCount(item.open_gates)} waiting for a reply in OpenClaw`:"")}</p>${wbRows(item.runs,run=>`<p><a href="#activity">${escapeHtml(run.task||run.run_id)}</a> · ${escapeHtml(run.channel)} · ${badge(run.waiting?"Waiting":run.status,run.status==="completed"?"ready":run.status==="running"?"running":"")} · ${escapeHtml(run.updated_at||"")}</p>`,"No runs from this entrypoint yet.")}</div></article>`,"No OpenClaw entrypoints. Create one under Library → Entrypoints.");}
