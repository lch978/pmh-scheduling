(() => {
  'use strict';
  const root=document.getElementById('prioritiesPage');if(!root)return;
  const $=id=>document.getElementById(id),esc=value=>String(value??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
  const initial=JSON.parse($('prioritiesData').textContent),copy=value=>JSON.parse(JSON.stringify(value));
  const fallbackDefaults={fairness:[1,100],primary_avoidance:[2,30],no_call:[3,10],spacing:[3,10],weekend_balance:[3,50],consecutive_weekends:[3,20],team_days:[3,10],team_weekends:[3,50],urology_weekends:[3,50],minimum_urology:[3,50],minimum_nlth:[3,50]};
  let rules=copy(initial.rules||[]),dirty=false,saving=false;
  function notify(text,kind='info'){const el=$('prioritiesMessage');el.textContent=text;el.className=`sw-message ${kind}`;el.hidden=!text;}
  function changed(){dirty=true;$('prioritiesSaveStatus').textContent='Unsaved priority changes';}
  function isInactive(rule){return rule.id==='no_call'&&$('noCallMode').value==='1';}
  function exclusive(rule){return rules.filter(r=>r.enabled!==false&&!isInactive(r)&&Number(r.priority)===Number(rule.priority)).length<=1;}
  function renderRules(){
    const sorted=rules.slice().sort((a,b)=>Number(a.priority)-Number(b.priority)||a.id.localeCompare(b.id));let lastPriority=null;
    $('softRuleCards').innerHTML=sorted.map(rule=>{
      let group='';if(Number(rule.priority)!==lastPriority){lastPriority=Number(rule.priority);group=`<div class="sp-priority-label">Priority ${esc(rule.priority)}<span>${lastPriority===1?'Highest soft priority':'After earlier priorities'}</span></div>`;}
      const enabled=rule.enabled!==false,inactive=isInactive(rule),alone=exclusive(rule),disabled=!enabled||inactive||alone;
      return `${group}<article class="sp-rule-card${!enabled?' is-disabled':''}" data-rule="${esc(rule.id)}"><div class="sp-rule-top"><label class="sp-rule-toggle"><input type="checkbox" data-rule-enable="${esc(rule.id)}"${enabled?' checked':''} aria-label="${esc('Enable '+rule.label)}"><span aria-hidden="true"></span></label><div class="sp-rule-copy"><h3>${esc(rule.label||rule.id)}</h3><p>${esc(rule.description||'')}</p></div><span class="sw-chip">${enabled?'On':'Off'}</span></div><div class="sp-rule-controls"><div class="sp-presets" role="group" aria-label="${esc(rule.label+' strength')}">${[['Low',25],['Medium',50],['High',100]].map(([name,weight])=>`<button type="button" data-rule-preset="${esc(rule.id)}" data-weight="${weight}" aria-pressed="${Number(rule.weight)===weight}"${disabled?' disabled':''}>${name}</button>`).join('')}</div>${alone&&enabled&&!inactive?'<span class="sp-exclusive-note">Exclusive priority: weight is not used.</span>':''}${!alone&&enabled&&!inactive&&!([25,50,100].includes(Number(rule.weight)))?`<span class="sp-exclusive-note">Custom weight: ${esc(rule.weight)}</span>`:''}<label class="sp-advanced-field">Priority<input type="number" min="1" max="99" step="1" value="${esc(rule.priority)}" data-rule-priority="${esc(rule.id)}"${!enabled||inactive?' disabled':''} aria-label="${esc(rule.label+' priority')}"></label><label class="sp-advanced-field">Weight<input type="number" min="1" max="10000" step="1" value="${esc(rule.weight)}" data-rule-weight="${esc(rule.id)}"${disabled?' disabled':''} aria-label="${esc(rule.label+' numeric weight')}"></label></div>${inactive?'<p class="sp-inactive-message">No-call is currently a hard rule. Soft strength applies only in soft mode.</p>':''}</article>`;
    }).join('');
  }
  function renderTeams(){
    const prefs=initial.team_day_prefs||{},teamNames=[...new Set([...(initial.teams||[]),...Object.keys(prefs)])].sort((a,b)=>String(a).localeCompare(String(b)));
    $('noTeamPreferences').hidden=!!teamNames.length;
    $('teamPreferencesBody').innerHTML=teamNames.map(team=>`<tr><th scope="row">${esc(team)}</th>${Array.from({length:7},(_,day)=>{
      const value=Number(prefs[team]?.[day]??0);return `<td><select data-team="${esc(team)}" data-weekday="${day}" data-pref-value="${value}" aria-label="${esc(team+' '+['Monday','Tuesday','Wednesday','Thursday','Friday','Saturday','Sunday'][day]+' preference')}">${[[-1,'Avoid'],[0,'Neutral'],[1,'Prefer'],[2,'No call']].map(([id,label])=>`<option value="${id}"${value===id?' selected':''}>${label}</option>`).join('')}</select></td>`;
    }).join('')}</tr>`).join('');
  }
  function collect(){
    const settings={};root.querySelectorAll('[data-setting]').forEach(el=>settings[el.dataset.setting]=el.type==='checkbox'?(el.checked?'1':'0'):el.value);
    const outgoing=copy(rules);for(const rule of outgoing){if(rule.id==='fairness')rule.threshold=Number(settings.fairness_hard_cap_range);if(rule.id==='spacing')rule.threshold=Number(settings.spacing_threshold);}
    const prefs={};root.querySelectorAll('[data-team]').forEach(el=>{(prefs[el.dataset.team]??={})[el.dataset.weekday]=Number(el.value);});
    return {rules:outgoing,settings,team_day_prefs:prefs};
  }
  $('softRuleCards').addEventListener('change',event=>{
    const el=event.target,id=el.dataset.ruleEnable||el.dataset.rulePriority||el.dataset.ruleWeight;if(!id)return;
    const rule=rules.find(r=>r.id===id);if(!rule)return;
    if(el.dataset.ruleEnable)rule.enabled=el.checked;
    else{if(!el.checkValidity()){el.reportValidity();return;}rule[el.dataset.rulePriority?'priority':'weight']=Number(el.value);}
    changed();renderRules();
  });
  $('softRuleCards').addEventListener('click',event=>{const el=event.target.closest('[data-rule-preset]');if(!el)return;const rule=rules.find(r=>r.id===el.dataset.rulePreset);if(rule){rule.weight=Number(el.dataset.weight);changed();renderRules();}});
  $('advancedPriorities').addEventListener('change',event=>root.classList.toggle('show-advanced',event.target.checked));
  root.querySelectorAll('[data-setting]').forEach(el=>el.addEventListener('change',()=>{changed();if(el.id==='noCallMode')renderRules();}));
  $('teamPreferencesBody').addEventListener('change',event=>{if(event.target.matches('[data-team]')){event.target.dataset.prefValue=event.target.value;changed();}});
  $('resetPriorities').addEventListener('click',()=>{
    if(!window.confirm('Restore the agreed soft-rule ordering, strengths, fairness target, preferred spacing and leave-credit window? Team preferences, call limits and the request deadline will stay unchanged.'))return;
    rules=initial.defaults?.length?copy(initial.defaults):rules.map(r=>({...r,enabled:true,priority:fallbackDefaults[r.id]?.[0]??3,weight:fallbackDefaults[r.id]?.[1]??50}));
    $('fairnessTarget').value='1';$('spacingThreshold').value='7';$('leaveCreditWindow').value='7';renderRules();changed();notify('Defaults restored in this form. Choose Save priorities to apply them.');
  });
  $('prioritiesForm').addEventListener('submit',async event=>{
    event.preventDefault();if(saving)return;if(!$('prioritiesForm').reportValidity())return;saving=true;root.querySelectorAll('button[type=submit]').forEach(b=>b.disabled=true);
    try{
      const response=await fetch('/scheduling_priorities',{method:'POST',credentials:'same-origin',headers:{'Content-Type':'application/json','Accept':'application/json','X-CSRFToken':document.querySelector('meta[name="csrf-token"]').content},body:JSON.stringify(collect())});
      if(!(response.headers.get('content-type')||'').includes('application/json'))throw new Error(response.redirected?'Your session has expired. Sign in again before saving.':'The server did not return a valid response. Settings have not been confirmed saved.');
      const data=await response.json();if(!response.ok||data.error)throw new Error(data.error||data.message||'Settings could not be saved.');
      if(data.rules||data.soft_rules)rules=copy(data.rules||data.soft_rules);dirty=false;renderRules();$('prioritiesSaveStatus').textContent='Saved to shared Supabase';notify('Priorities saved. New generations will use these settings. Existing schedules are unchanged.','success');
    }catch(error){notify(error.message,'error');}finally{saving=false;root.querySelectorAll('button[type=submit]').forEach(b=>b.disabled=false);}
  });
  window.addEventListener('beforeunload',event=>{if(dirty){event.preventDefault();event.returnValue='';}});
  renderRules();renderTeams();
})();
