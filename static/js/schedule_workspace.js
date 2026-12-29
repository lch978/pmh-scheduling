(() => {
  'use strict';
  const root = document.getElementById('scheduleWorkspace');
  if (!root) return;
  const $ = id => document.getElementById(id);
  const esc = value => String(value ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
  const clone = value => JSON.parse(JSON.stringify(value || {}));
  const phoneLayout = window.matchMedia('(max-width: 900px)');
  const surgeonPicker = new window.SurgeonPicker(root, phoneLayout);
  const state = {context:null,schedule:{},locks:{},levelLocks:new Set(),manual:{},report:null,accepted:new Set(),reviewReady:false,optimization:null,version:null,published:false,dirty:false,revision:0,contextToken:0,validationToken:0,generation:null,validationTimer:null,priorDirty:{m1:{},m2:{}},busy:false,saving:false};
  let phoneDay = null;
  let phoneTab = 'Roster';
  let desktopTab = 'Balance';
  const csrf = document.querySelector('meta[name="csrf-token"]')?.content || '';
  const levels = ['1A','1B','Urology','2A','2B','3','4'];
  const initialQuery = new URLSearchParams(location.search);
  const selectedMonthParts = () => { const [year,month] = $('scheduleMonth').value.split('-').map(Number); return {year,month}; };
  const monthParts = () => state.context ? {year:Number(state.context.year),month:Number(state.context.month)} : selectedMonthParts();
  function restoreMonthInput() { if(state.context)$('scheduleMonth').value=`${state.context.year}-${String(state.context.month).padStart(2,'0')}`; }
  const dateLabel = day => new Intl.DateTimeFormat('en-GB',{day:'numeric',month:'short',timeZone:'UTC'}).format(new Date(`${day}T12:00:00Z`));
  const fullDayFormat = new Intl.DateTimeFormat('en-GB', {weekday:'short',day:'numeric',month:'long',timeZone:'UTC'});
  const fullDayLabel = day => fullDayFormat.format(new Date(`${day}T12:00:00Z`));
  const monthLabel = () => { const {year,month}=monthParts(); return new Intl.DateTimeFormat('en-GB',{month:'long',year:'numeric',timeZone:'UTC'}).format(new Date(Date.UTC(year,month-1,1))); };
  function message(text,kind='info') { const el=$('workspaceMessage'); $('workspaceMessageText').textContent=text; el.className=`sw-message ${kind}`; el.hidden=!text; }
  async function readGeneration(response, onProgress) {
    // Network chunks can split a JSON line or contain several updates.
    const reader = response.body?.getReader();
    const decoder = new TextDecoder();
    let buffer = '', result;
    while (true) {
      const {value, done} = reader ? await reader.read() : {done: true};
      buffer += reader ? decoder.decode(value, {stream: !done}) : await response.text();
      const lines = buffer.split('\n');
      buffer = done ? '' : lines.pop();
      for (const line of lines) {
        if (!line.trim()) continue;
        const update = JSON.parse(line);
        if (update.status === 'running') onProgress(update.progress);
        else result = update;
      }
      if (done) break;
    }
    if (!result) throw new Error('The connection ended before the schedule arrived. Please try again.');
    return result;
  }
  async function api(url,body,{onProgress, ...options}={}) {
    const accept = onProgress ? 'application/x-ndjson' : 'application/json';
    const multipart = body instanceof FormData;
    const headers = {Accept:accept, ...options.headers};
    if (body !== undefined) {
      headers['X-CSRFToken'] = csrf;
      if (!multipart) headers['Content-Type'] = 'application/json';
    }
    const response = await fetch(url, {
      credentials:'same-origin', ...options, method:body===undefined?'GET':'POST',
      headers, body:multipart ? body : JSON.stringify(body),
    });
    if (multipart && response.status === 413) throw new Error('The file is too large. Upload just one month of calls.');
    const type=response.headers.get('content-type')||'';
    if (onProgress && response.ok && type.includes('application/x-ndjson')) return readGeneration(response, onProgress);
    if(!type.includes('application/json')) throw new Error(response.redirected?'Your administrator session has expired. Sign in again, then reload this page.':'The server did not return a valid response. Your changes have not been saved.');
    const data=await response.json();
    if(!response.ok || data.error) throw new Error(data.error || data.message || (Array.isArray(data.errors)?data.errors.join(' '):`Request failed (${response.status}).`));
    return data;
  }
  function surgeon(id) { return (state.context?.surgeons||[]).find(s=>String(s.id)===String(id)); }
  function callLevels(s) { return Array.isArray(s?.call_levels)?s.call_levels:String(s?.call_levels||'').split(',').map(x=>x.trim()).filter(Boolean); }
  function normalize(schedule) {
    const result={}; const names=new Map((state.context?.surgeons||[]).map(s=>[s.name,s.id]));
    for(const day of state.context?.days||[]) { result[day]={}; for(const level of levels) { const value=schedule?.[day]?.[level]; result[day][level]=value==null||value===''||Number(value)===-1?null:(surgeon(value)?.id ?? names.get(value) ?? value); } }
    return result;
  }
  function normalizeLocks(locks) {
    const result={}; const names=new Map((state.context?.surgeons||[]).map(s=>[s.name,s.id]));
    for(const [day,row] of Object.entries(locks||{})) { if(!state.context?.days?.includes(day)||!row||typeof row!=='object')continue; for(const [level,val] of Object.entries(row)) { if(!levels.includes(level)||val===null||val==='')continue; (result[day]??={})[level]=Number(val)===-1?-1:(surgeon(val)?.id??names.get(val)??val); } }
    return result;
  }
  function holiday(day) { return new Date(`${day}T12:00:00Z`).getUTCDay()%6===0 || (state.context?.holidays||[]).includes(day); }
  function mirrored(day) {
    const row=state.schedule[day]||{}, a=surgeon(row['1A']), u=surgeon(row.Urology);
    return !!(a && callLevels(a).includes('1A') && u && callLevels(u).length===1 && callLevels(u)[0]==='Urology' && row['1B'] && String(row['1B'])===String(row['1A']));
  }
  function required(day,level) {
    if(level==='Urology')return holiday(day);
    if(level==='2B') { const ls=callLevels(surgeon(state.schedule[day]?.['2A'])); return ls.includes('2A')&&!ls.includes('2B'); }
    if(level==='1B'&&mirrored(day))return false;
    return true;
  }
  function availability(day,id) {
    return state.context?.availability_status?.[day]?.[String(id)] || {status:'unknown',label:'Availability not loaded',reasons:[]};
  }
  function assignmentTitle(day,id) {
    const person=surgeon(id);if(!person)return 'Unfilled';
    const info=availability(day,id);
    return `${person.name} — ${info.label}${info.reasons?.length?' · '+info.reasons.join('; '):''}`;
  }
  function options(level, selected, day, row) {
    // A declared 1A may also cover 1B beside a Urology-only surgeon.
    const uro = callLevels(surgeon(row.Urology));
    const canMirror = level === '1B' && uro.length === 1 && uro[0] === 'Urology';
    const eligible = s => s.eligible_levels.includes(level) ||
      (canMirror && String(s.id) === String(row['1A']) && callLevels(s).includes('1A'));
    const rank={available:0,no_call:1,unavailable:2,unknown:3};
    const surgeons=state.context.surgeons.filter(s => eligible(s) || String(s.id) === String(selected)).sort((a,b)=>(day?(rank[availability(day,a.id).status]??3)-(rank[availability(day,b.id).status]??3):0)||a.name.localeCompare(b.name));
    const opt=s=>{
      const info=day?availability(day,s.id):null;
      return `<option value="${esc(s.id)}"${String(s.id)===String(selected)?' selected':''} ${eligible(s) ? '' : 'hidden disabled'}${info?` data-availability="${esc(info.status)}" data-status-label="${esc(info.label)}" data-reasons="${esc((info.reasons||[]).join('; '))}"`:''}>${esc(s.name)}</option>`;
    };
    return `<option value=""${selected==null||selected===''||Number(selected)===-1?' selected':''}>— Unfilled —</option>`+surgeons.map(opt).join('');
  }
  function setDirty(dirty=true) { state.dirty=dirty; $('scheduleStatus').textContent=dirty?'Unsaved':state.published?'Published':state.version?'Draft':'New'; $('scheduleStatus').className=`sw-chip ${dirty?'warn':state.published?'good':''}`; $('saveStatus').textContent=dirty?'Unsaved changes':state.version?`${state.published?'Published':'Saved'} version ${state.version}`:'New schedule'; }
  function availabilityControls() {
    const disabled=!state.context||state.busy||state.saving;
    ['generateButton','importButton','saveDraftButton','publishButton','versionSelect','savePriorButton','clearLocksButton','saveCreditsButton','exportExcelButton','exportRequestsButton'].forEach(id=>{$(id).disabled=disabled;});
    const chooseMonth = !state.busy && !state.saving && (state.context || root.classList.contains('sw-month-error'));
    $('scheduleMonth').disabled = !chooseMonth;
    $('loadMonthButton').disabled = !chooseMonth;
    root.querySelectorAll('#rosterTable select,#rosterTable button,#priorEditor select,#priorEditor button').forEach(el=>el.disabled=disabled);
    $('manageVersions').disabled = disabled || !state.context.versions.length;
    $('generateButton').disabled = disabled || state.levelLocks.size === levels.length;
    $('toggleAllLevels').disabled = disabled;
    $('levelLocks').querySelectorAll('button').forEach(b => b.disabled = disabled);
    root.querySelectorAll('[data-lock-level]').forEach(b => b.disabled = disabled || state.levelLocks.has(b.dataset.lockLevel));
    if(disabled)surgeonPicker.close();
    $('cancelSolveButton').disabled=!state.generation;reviewControls();
  }
  function initialPhoneDay(days) {
    const today = new Intl.DateTimeFormat('sv-SE', {
      timeZone:'Asia/Hong_Kong', year:'numeric', month:'2-digit', day:'2-digit'
    }).format(new Date());
    return days.includes(today) ? today : days[0];
  }
  function renderPhoneCalendar(days) {
    const visible = phoneLayout.matches && days.length > 0;
    $('phoneMonth').hidden = !visible;
    $('phoneDayHeader').hidden = !visible;
    if (!visible) return;
    const grid = $('phoneCalendar');
    const first = new Date(`${days[0]}T12:00:00Z`);
    const leading = first.getUTCDay();
    const cells = Math.ceil((leading + days.length) / 7) * 7;
    if (grid.dataset.firstDay !== days[0]) {
      grid.innerHTML = Array.from({length:cells}, (_, index) => {
        const day = days[index - leading];
        const date = new Date(first.getTime() + (index - leading) * 86400000);
        if (!day) return `<span class="sw-phone-date sw-outside-month" aria-hidden="true">${date.getUTCDate()}</span>`;
        const weekend = index % 7 === 0 || index % 7 === 6;
        const publicHoliday = (state.context.holidays || []).includes(day);
        const style = `${weekend ? ' sw-phone-weekend' : ''}${publicHoliday ? ' sw-phone-holiday' : ''}`;
        return `<button type="button" class="sw-phone-date${style}" data-phone-day="${esc(day)}"><span>${date.getUTCDate()}</span><span class="sw-phone-date-marks" aria-hidden="true"></span></button>`;
      }).join('');
      grid.dataset.firstDay = days[0];
    }
    grid.setAttribute('aria-label', `${monthLabel()} dates`);
    $('phoneDayTitle').textContent = fullDayLabel(phoneDay);
    const index = days.indexOf(phoneDay);
    $('phonePreviousDay').disabled = index === 0;
    $('phoneNextDay').disabled = index === days.length - 1;
  }
  function generationLocks() {
    const locks = clone(state.locks);
    for (const level of state.levelLocks) {
      for (const day of state.context.days) {
        (locks[day] ??= {})[level] ??= state.schedule[day]?.[level] ?? -1;
      }
    }
    return locks;
  }
  function levelButton(level) {
    const locked = state.levelLocks.has(level);
    const label = `${locked ? 'Unlock' : 'Lock'} ${level} for the whole month`;
    return `<button type="button" class="sw-level-toggle" data-level-lock="${level}" aria-label="${label}" title="${label}" aria-pressed="${locked}">${level}<span aria-hidden="true">${locked ? '◆' : '◇'}</span></button>`;
  }
  function renderLevelLocks(locks) {
    const open = levels.filter(level => !state.levelLocks.has(level));
    $('levelLocks').innerHTML = levels.map(levelButton).join('');
    $('toggleAllLevels').textContent = open.length ? 'Lock all' : 'Unlock all';
    $('levelsToGenerate').textContent = open.length === levels.length ? 'All levels open' :
      open.length ? `Open for generation · ${open.join(', ')}` : 'Unlock a level to generate.';
    $('lockedCount').textContent = `${Object.values(locks).reduce((n,row)=>n+Object.keys(row).length,0)} fixed`;
  }
  function changeLevelLocks(button) {
    if (!state.context || state.busy || state.saving) return;
    const level = button.dataset.levelLock;
    const host = button.closest('#levelLocks, thead');
    if (!level) state.levelLocks = new Set(state.levelLocks.size === levels.length ? [] : levels);
    else if (state.levelLocks.has(level)) state.levelLocks.delete(level);
    else state.levelLocks.add(level);
    renderRoster();
    (level ? host.querySelector(`[data-level-lock="${level}"]`) : button).focus({preventScroll:true});
    validate().catch(()=>{});
  }
  function renderRoster() {
    surgeonPicker.close();
    const days=state.context?.days||[]; $('rosterEmpty').hidden=!!days.length;
    if (!days.includes(phoneDay)) phoneDay = days.length ? initialPhoneDay(days) : null;
    const locks = generationLocks();
    const shownDays=phoneLayout.matches&&phoneDay?[phoneDay]:days;
    $('rosterTable').querySelector('thead').innerHTML=`<tr><th scope="col">Date</th>${levels.map(l=>`<th scope="col">${levelButton(l)}</th>`).join('')}</tr>`;
    $('rosterTable').querySelector('tbody').innerHTML=shownDays.map(day=>{
      const dt=new Date(`${day}T12:00:00Z`),wk=dt.getUTCDay()%6===0,ph=(state.context.holidays||[]).includes(day);
      return `<tr data-date="${esc(day)}" class="${wk?'sw-weekend ':''}${ph?'sw-holiday':''}"><th scope="row"><span class="sw-day-number">${dt.getUTCDate()}</span>${ph?'<span class="sw-day-ph" title="Public holiday">PH</span>':''}<span class="sw-day-name">${dt.toLocaleDateString('en-GB',{weekday:'short',timeZone:'UTC'})}</span></th>${levels.map(level=>{
        const val=state.schedule[day]?.[level],fixed=Object.hasOwn(locks[day]||{},level),covered=level==='1B'&&mirrored(day);
        const needed=required(day,level);
        return `<td>
          <div class="sw-phone-only sw-phone-duty"><strong>${esc(level)}</strong>${level==='Urology'&&!needed?'<small>Optional</small>':''}</div>
          <div class="sw-cell${!val&&needed?' is-empty':''}${fixed?' is-fixed':''}" data-cell-day="${esc(day)}" data-cell-level="${esc(level)}">
            <select id="roster-${esc(day)}-${esc(level)}" data-surgeon-select data-day="${esc(day)}" data-level="${esc(level)}" data-picker-day="${esc(day)}" aria-label="${esc(dateLabel(day)+' '+level+' surgeon')}">${options(level,val,day,state.schedule[day])}</select>
            <button type="button" class="sw-lock" data-lock-day="${esc(day)}" data-lock-level="${esc(level)}" aria-pressed="${fixed}" title="${state.levelLocks.has(level)?'Unlock the level first':fixed?'Unlock: allow regeneration to change this assignment':'Fix this assignment for generation'}" aria-label="${esc((fixed?'Unlock ':'Fix ')+dateLabel(day)+' '+level)}">${fixed?'◆':'◇'}</button>
          </div>${covered?'<span class="sw-covered">Covered by 1A</span>':''}</td>`;
      }).join('')}</tr>`;
    }).join('');
    renderLevelLocks(locks);
    renderPhoneCalendar(days);
    surgeonPicker.enhance($('rosterTable'));highlight(); markIssues(); availabilityControls();
  }
  function showPhoneDay(day, jump=false) {
    if (!state.context?.days?.includes(day)) return;
    if (day !== phoneDay) {
      phoneDay = day;
      renderRoster();
    }
    if (jump) {
      $('phoneDayTitle').focus({preventScroll:true});
      $('phoneDayHeader').scrollIntoView({block:'start'});
    }
  }
  function stepPhoneDay(offset) {
    const days = state.context?.days || [];
    showPhoneDay(days[days.indexOf(phoneDay) + offset]);
  }
  function highlight() {
    const selected=$('surgeonFilter').value;
    root.querySelectorAll('.sw-cell').forEach(cell=>{const value=cell.querySelector('select').value;cell.classList.toggle('is-highlight',!!selected&&value===selected);cell.classList.toggle('is-dimmed',!!selected&&!!value&&value!==selected);});
  }
  function isAccepted(issue) { return !!issue.id&&state.accepted.has(issue.id); }
  function issueCells(issue) {
    if(Array.isArray(issue.affected_cells))return issue.affected_cells;
    return issue.day&&levels.includes(issue.level)?[{day:issue.day,level:issue.level}]:[];
  }
  function markPhoneDates(issuesByCell) {
    if (!phoneLayout.matches || !state.context) return;
    const labels = {hard:'Mandatory warning', vacancy:'Required vacancy', soft:'Preference', accepted:'Accepted exception'};
    for (const button of $('phoneCalendar').querySelectorAll('[data-phone-day]')) {
      const day = button.dataset.phoneDay;
      const issues = levels.flatMap(level => issuesByCell.get(`${day}|${level}`) || []);
      const active = issues.filter(issue => !isAccepted(issue));
      const flags = [];
      if (active.some(issue => issue.severity === 'hard')) flags.push('hard');
      if (levels.some(level => !state.schedule[day]?.[level] && required(day,level))) flags.push('vacancy');
      if (active.some(issue => issue.severity === 'soft')) flags.push('soft');
      if (!active.length && issues.some(isAccepted)) flags.push('accepted');
      button.setAttribute('aria-pressed', String(day === phoneDay));
      const monthDay = [fullDayLabel(day), ...(button.classList.contains('sw-phone-holiday') ? ['Public holiday'] : [])];
      button.setAttribute('aria-label', [...monthDay, ...flags.map(flag => labels[flag])].join(', '));
      button.querySelector('.sw-phone-date-marks').innerHTML = flags.map(flag => `<i class="sw-phone-mark ${flag}"></i>`).join('');
    }
  }
  function markIssues() {
    const issuesByCell=new Map();
    for(const issue of state.report?.issues||[])for(const position of issueCells(issue)) {
      const key=`${position.day}|${position.level}`;
      if(!issuesByCell.has(key))issuesByCell.set(key,[]);
      issuesByCell.get(key).push(issue);
    }
    root.querySelectorAll('.sw-cell').forEach(cell=>{
      const {cellDay:day,cellLevel:level}=cell.dataset,issues=issuesByCell.get(`${day}|${level}`)||[];
      const active=issues.filter(issue=>!isAccepted(issue)),hard=active.some(issue=>issue.severity==='hard');
      cell.classList.toggle('has-hard-issue',hard);
      cell.classList.toggle('has-issue',!hard&&active.length>0);
      cell.classList.toggle('has-accepted-issue',!active.length&&issues.some(isAccepted));
      const select=cell.querySelector('select'),details=issues.map(issue=>`${isAccepted(issue)?'Accepted':issue.severity==='hard'?'Mandatory rule':'Preference'}: ${issue.message||issue.code}`);
      select.title=[assignmentTitle(day,state.schedule[day]?.[level]),...details].join('\n');
      const trigger=cell.querySelector('[data-surgeon-picker]');
      if(trigger)trigger.title=[surgeon(state.schedule[day]?.[level])?.name||'Unfilled',...details].join('\n');
      cell.title=details.join('\n');
    });
    markPhoneDates(issuesByCell);
  }
  function invalidateCellAcceptance(day,level) {
    for(const issue of state.report?.issues||[])if(issueCells(issue).some(cell=>cell.day===day&&cell.level===level))state.accepted.delete(issue.id);
  }
  function renderVersionList() {
    $('versionTitle').textContent = `Versions · ${monthLabel()}`;
    const versions = [...state.context.versions].sort((a,b) => b.version - a.version);
    $('versionList').innerHTML = versions.map(v => {
      const name = v.version_name || v.name || '';
      const title = `v${v.version}${name && name !== 'v'+v.version ? ' · '+name : ''}`;
      return `<div class="sw-version-row"><strong>${esc(title)}${v.version === state.version ? ' (open)' : ''}</strong>
        ${v.published ? '<span class="sw-chip good">Published · protected</span>' :
          `<button type="button" class="btn btn-ghost btn-sm" data-delete-version="${v.version}" aria-label="Delete ${esc(title)}">Delete</button>`}
      </div>`;
    }).join('') || '<p>No saved versions for this month.</p>';
  }
  async function deleteVersion(version) {
    const target = state.context.versions.find(v => v.version === version);
    if (!target || target.published || state.saving || state.busy) return;
    const name = target.version_name || target.name || '';
    if (!window.confirm(`Permanently delete version ${version} “${name}” for ${monthLabel()}? This cannot be undone.`)) return;
    state.saving = true;
    availabilityControls();
    const status = $('versionMessage');
    status.className = '';
    status.textContent = 'Deleting…';
    $('versionList').querySelectorAll('button').forEach(b => b.disabled = true);
    try {
      await api('/delete_schedule_version', {...monthParts(), version, version_id:target.version_id});
      state.context.versions = state.context.versions.filter(v => v.version !== version);
      if (state.version === version) {
        state.version = null;
        state.published = false;
        setDirty();
      }
      renderVersions();
      status.textContent = `Version ${version} deleted.`;
    } catch (error) {
      status.className = 'error';
      status.textContent = error.message;
    } finally {
      state.saving = false;
      renderVersionList();
      availabilityControls();
    }
  }
  function renderVersions() {
    const versions=state.context?.versions||[];
    if (state.context) {
      const current = versions.find(v => v.version === state.version);
      const query = new URLSearchParams(monthParts());
      if (current?.version_id) query.set('version_id', current.version_id);
      history.replaceState(null, '', '?' + query);
    }
    $('versionSelect').innerHTML='<option value="">New / unsaved schedule</option>'+versions.map(v=>`<option value="${esc(v.version)}"${String(v.version)===String(state.version)?' selected':''}>${esc(v.version_name||v.name||`Version ${v.version}`)}${v.published?' · Published':''}</option>`).join('');
    $('overwriteVersion').disabled=!state.version; if(!state.version)$('overwriteVersion').checked=false;
  }
  function renderPrior() {
    surgeonPicker.close();
    state.priorDirty={m1:{},m2:{}};
    const prior=state.context.prior||{},parts=monthParts(), first=new Date(Date.UTC(parts.year,parts.month-1,1));
    const fallback={m1:new Date(first.getTime()-86400000).toISOString().slice(0,10),m2:new Date(first.getTime()-172800000).toISOString().slice(0,10)};
    prior.dates={...fallback,...(prior.dates||{})}; state.context.prior=prior;
    $('priorStatus').textContent=prior.needs_confirmation?'Needs review':'Ready';$('priorStatus').className=`sw-chip ${prior.needs_confirmation?'warn':'good'}`;
    $('priorSource').textContent=prior.needs_confirmation?'No complete published history is available. Enter the last two days, or explicitly confirm unfilled dates had no calls.':prior.published_available?'Loaded from the published previous-month schedule. Corrections are allowed.':'Using the confirmed prior-month assignments.';
    $('priorEditor').innerHTML=['m2','m1'].map(key=>{
      const day=prior.dates[key], row={...(prior.schedule?.[day]||prior[key]||{}),...(prior.corrections?.[key]||{})};
      return `<div class="sw-prior-date">${esc(dateLabel(day))}</div>${levels.map(level=>{
        const raw=row[level],value=surgeon(raw)?.id??(state.context.surgeons||[]).find(s=>s.name===raw)?.id??raw;
        return `<label class="sw-prior-row">${esc(level)}<select id="prior-${key}-${esc(level)}" data-surgeon-select data-prior="${key}" data-prior-level="${esc(level)}" data-picker-day="${esc(day)}" aria-label="${esc(dateLabel(day)+' previous '+level)}">${options(level,value,day,row)}</select></label>`;
      }).join('')}`;
    }).join('');
    surgeonPicker.enhance($('priorEditor'));
    $('priorConfirmedEmpty').checked=!!prior.confirmed_empty;$('priorDetails').open=!!prior.needs_confirmation;
  }
  function priorPayload() {
    const corrections=state.context?.prior?.corrections||{};
    const payload={m1:{},m2:{}};
    for(const key of ['m1','m2']) {
      for(const [level,value] of Object.entries(corrections[key]||{}))if(levels.includes(level))payload[key][level]=value;
      Object.assign(payload[key],state.priorDirty[key]||{});
    }
    return payload;
  }
  function renderCredits() {
    $('manualCredits').innerHTML=(state.context.surgeons||[]).map(s=>`<label class="sw-credit-row"><span>${esc(s.name)}</span><input type="number" step="1" min="-31" max="31" value="${esc(s.manual_call_credit??0)}" data-credit-id="${esc(s.id)}" aria-label="${esc(s.name+' signed call adjustment')}"></label>`).join('');
  }
  function renderConstraints() {
    const c=state.context.config||{},caps=state.context.max_calls||state.context.max_calls_config||{};
    const rules=state.context.soft_rules||[];
    $('constraintsList').innerHTML=`<div class="sw-rule"><div class="sw-rule-title">Mandatory automatic rules <span class="sw-chip">Always checked</span></div><ul class="sw-rule-list"><li>Eligibility and supervision; one call per calendar day with the agreed combined duties.</li><li>Daily: 1A, 1B, 2A, 3 and 4. Urology is required on weekends / holidays and optional on weekdays.</li><li>Supervised 2A requires 2B; independent 2A has no 2B.</li><li>At least 3 calendar days between calls.</li><li>Unavailable and study leave are blocked.</li><li>No-call requests: <strong>${String(c.no_call_hard??'1')==='1'?'hard blocks':'soft preferences'}</strong>, including derived requests.</li><li>2B+3 and 3+4 subgroup pairing restrictions.</li><li>NLTH: today and tomorrow must both be weekends / holidays.</li></ul></div><div class="sw-rule"><div class="sw-rule-title">Monthly maximums <a href="/config_max_calls">Edit</a></div><p>Group 1: ${esc(caps['1']??'—')} · Group 2: ${esc(caps['2']??'—')}<br>Group 3: ${esc(caps['3']??10)} · Group 4: ${esc(caps['4']??10)}<br>Weekend / holiday: ${esc(c.max_weekend_calls??3)}<br>Urology-only: ${esc(caps.urology_max??'—')}<br>2A-only → 1A: ${esc(caps.l2g1_1a??4)} per surgeon / ${esc(caps.l2g1_1a_total??8)} total</p><details class="sw-details"><summary>Role limits &amp; minimum targets</summary><p>2B+3 subgroup: ${esc(caps.l2g4_max_2b??1)} at 2B / ${esc(caps.l2g4_max_3??10)} at 3.<br>3+4 subgroup: ${esc(caps.level34_max_3??caps['3']??10)} at 3 / ${esc(caps.level34_max_4??caps['4']??10)} at 4.</p><p>Minimum targets: Urology-only ${esc(caps.urology_min??2)}; NLTH ${esc(c.min_calls_nlth??3)}. Shortfalls are reported.</p></details></div><div class="sw-rule"><div class="sw-rule-title">Fairness &amp; credits <span class="sw-chip">Current month</span></div><p>Target range ≤ ${esc(c.fairness_hard_cap_range??1)} adjusted call. One credit per ${esc(c.unavail_credit_days??7)} leave days. NLTH is excluded from cohort comparisons. G2A balances 2A-only surgeons. G2B includes 2A+2B surgeons. The 2B+3 subgroup balances in <strong>${c.l2g4_balance_group==='G2B'?'G2B':'G3'}</strong>.</p></div><div class="sw-divider"></div>${rules.slice().sort((a,b)=>Number(a.priority)-Number(b.priority)).map(r=>`<div class="sw-rule"><div class="sw-rule-title">${esc(r.label||r.id)} <span class="sw-chip">${r.enabled===false?'Off':`Priority ${esc(r.priority)}`}</span></div><p>${esc(r.description||'')}${r.enabled!==false?` · Weight ${esc(r.weight)}`:''}</p></div>`).join('')}`;
  }
  function renderBalance(cohorts) {
    $('fairnessMetric').textContent=cohorts.length?`${cohorts.filter(g=>g.within_target??Number(g.range)<=Number(g.target??1)).length} / ${cohorts.length}`:'—';
    $('balanceGroups').innerHTML=cohorts.length?cohorts.map(g=>{
      const members=g.members||[], within=g.within_target??Number(g.range)<=Number(g.target??1), maximum=Math.max(1,...members.map(m=>Number(m.adjusted)||0));
      const description=g.id==='G2A'?'2A-only surgeons':g.id==='G2B'?'2B surgeons, including 2A+2B-qualified':'';
      return `<section class="sw-cohort" data-cohort="${esc(g.id)}"><div class="sw-cohort-head"><div><h3>${esc(g.id||'')} · ${esc(g.name||'Call group')}</h3><div class="sw-cohort-sub">${members.length} surgeons · target ≤ ${esc(g.target??1)}</div>${description?`<div class="sw-cohort-sub">${esc(description)}</div>`:''}</div><span class="sw-chip ${within?'good':'warn'}">Range ${esc(g.range??'—')}</span></div><table class="sw-balance-table"><thead><tr><th scope="col">Surgeon</th><th scope="col">Calls</th><th scope="col">Credit</th><th scope="col">Adjusted</th></tr></thead><tbody>${members.map(m=>`<tr data-surgeon-id="${esc(m.surgeon_id??m.id)}"><td title="${esc(m.name)}">${esc(m.name)}<div class="sw-balance-bar"><span style="width:${Math.max(0,Math.min(100,Number(m.adjusted||0)/maximum*100))}%"></span></div></td><td>${esc(m.raw??m.calls??0)}</td><td title="${esc(`Leave: ${m.leave_credit??0}; manual: ${m.manual_credit??0}`)}">${esc(m.credit??Number(m.adjusted??0)-Number(m.raw??m.calls??0))}</td><td>${esc(m.adjusted??m.raw??0)}</td></tr>`).join('')}</tbody></table></section>`;
    }).join(''):'<p class="sw-empty">No comparable fairness groups for this month.</p>';
  }
  function updateLiveBalance() {
    if(!state.report)return;
    // Reuse the validator's cohort membership and credits. Only call-day totals
    // change when a roster cell changes, and combined duties count once per day.
    const counts=new Map();
    for(const day of state.context?.days||[]) {
      const assigned=new Set(Object.values(state.schedule[day]||{}).filter(id=>id!=null&&id!==''&&Number(id)!==-1).map(String));
      for(const id of assigned)counts.set(id,(counts.get(id)||0)+1);
    }
    const current=Array.isArray(state.report.cohorts)?state.report.cohorts:Object.values(state.report.cohorts||{});
    const cohorts=current.map(group=>{
      const members=(group.members||[]).map(member=>{
        const raw=counts.get(String(member.surgeon_id??member.id))||0;
        const credit=Number(member.credit??(Number(member.adjusted??0)-Number(member.raw??member.calls??0)));
        return {...member,raw,calls:raw,credit,adjusted:raw+credit};
      });
      const totals=members.map(member=>member.adjusted),range=totals.length?Math.max(...totals)-Math.min(...totals):0;
      const target=Number(group.target??1);
      return {...group,members,range,within_target:range<=target,overflow:Math.max(0,range-target)};
    });
    state.report={...state.report,cohorts};renderBalance(cohorts);
    $('balanceUpdateStatus').textContent='Totals updated. Checking rules…';
  }
  function renderReport(report) {
    state.report=report||{}; const coverage=report?.coverage||{},cohorts=Array.isArray(report?.cohorts)?report.cohorts:Object.values(report?.cohorts||{}),issues=report?.issues||[];
    $('coverageMetric').textContent=coverage.required!=null?`${coverage.filled??Math.max(0,coverage.required-(coverage.empty??0))} / ${coverage.required}`:'—';
    const currentIds=new Set(issues.map(issue=>issue.id));state.accepted=new Set([...state.accepted].filter(id=>currentIds.has(id)));state.reviewReady=true;
    renderBalance(cohorts);
    $('balanceUpdateStatus').textContent='Totals and rules up to date.';
    const opt=state.optimization||(report?.stages?report:report?.optimization);
    $('optimizationStatus').hidden=!opt;
    if(opt){
      const explanations={met:'Fairness target achieved.',proven_impossible_at_this_priority:'The fairness target cannot be met at the current higher-priority results (proven).',not_proven:'The fairness target was not achieved. Infeasibility has not been proven; a longer run may help.',disabled_or_not_run:'Fairness optimization was disabled or did not complete.'};
      const status=typeof opt==='string'?opt:(explanations[opt.fairness_target_status]||opt.message||opt.fairness_message||opt.status||opt.solver_status||'Generation completed.');
      const coverage=typeof opt==='object'&&Object.hasOwn(opt,'coverage_proven_optimal')?(opt.coverage_proven_optimal?'Maximum required coverage was proven.':'Coverage is valid, but was not proven maximal.'):'';
      const stages=opt.stages||[];
      $('optimizationStatus').innerHTML=`<strong>${esc(String(status).replace(/_/g,' '))}</strong>${coverage?`<p>${esc(coverage)}</p>`:''}${stages.length?`<details><summary>Optimization stages</summary>${stages.map(stage=>`<p>${esc((stage.rules||[]).map(id=>(state.context.soft_rules||[]).find(r=>r.id===id)?.label||id).join(' + ')||String(stage.name||'Stage').replace(/_/g,' '))}: <strong>${stage.proven_optimal?'proven best':stage.status==='FEASIBLE'?'valid, not proven best':'not completed'}</strong></p>`).join('')}</details>`:''}`;
      $('optimizationStatus').className=`sw-proof ${opt.fairness_target_status==='met'?'good':''}`;
    }
    renderWarnings();markIssues();
  }
  const ruleLabels={
    unavailable:'Unavailability',study_leave:'Study leave',no_call:'No-call requests',team_no_call:'Team no-call weekdays',
    minimum_rest:'Minimum rest (3 days)',eligibility:'Duty eligibility',same_day_duties:'Same-day duties',
    supervision_required:'Required 2B supervision',unnecessary_supervisor:'Independent 2A supervision',supervisor_without_2a:'2B without 2A',
    exceptional_primary_support:'1B support for exceptional 1A',urology_mirror:'Combined 1B and Urology',
    subgroup_2b_3:'2B+3 subgroup pairing',subgroup_3_4:'3+4 subgroup pairing',nlth_date:'NLTH dates',
    monthly_cap:'Monthly call limits',weekend_cap:'Weekend / holiday call limits',role_cap:'Role call limits',
    subgroup_role_cap:'Subgroup duty limits',urology_cap:'Urology-only call limit',
    primary_individual_cap:'Individual exceptional 1A limit',primary_total_cap:'Combined exceptional 1A limit',
    fairness:'Monthly fairness',weekend_balance:'Weekend / holiday balance',preferred_spacing:'Preferred spacing',
    successive_weekends:'Successive weekends',exceptional_primary:'Exceptional 1A assignments',
    urology_weekend:'Urology-only weekend calls',team_day_preference:'Team weekday preferences',
    team_weekend_distribution:'Team weekend distribution',minimum_urology:'Urology minimum target',minimum_nlth:'NLTH minimum target'
  };
  function ruleLabel(code) { return ruleLabels[code]||String(code).replace(/_/g,' '); }
  function matchesWarningFilter(issue) {
    const filter=$('warningFilter').value;
    return filter==='all'||filter==='override'&&issue.override||issue.severity===filter;
  }
  function reviewControls() {
    const disabled=!state.context||state.busy||state.saving||!state.reviewReady;
    root.querySelectorAll('[data-accept-issue],[data-restore-issue]').forEach(button=>button.disabled=disabled||!(button.dataset.acceptIssue||button.dataset.restoreIssue));
    const pending=(state.report?.issues||[]).filter(issue=>issue.id&&!isAccepted(issue)&&matchesWarningFilter(issue));
    $('warningRule').disabled=disabled||!pending.length;
    const selected=pending.filter(issue=>issue.code===$('warningRule').value);
    $('acceptRuleButton').disabled=disabled||!selected.length;
    $('acceptRuleButton').textContent=selected.length?`Accept ${selected.length} current exception${selected.length===1?'':'s'}`:'Accept current exceptions';
    $('restoreExceptionsButton').disabled=disabled||!state.accepted.size;
  }
  function warningCard(issue,accepted=false) {
    const primaryDate = issue.day ? `<button type="button" data-jump-day="${esc(issue.day)}">${esc(dateLabel(issue.day))}${issue.level?' · '+esc(issue.level):''}</button>` : '';
    const relatedDates = issue.code === 'minimum_rest' || issue.code === 'preferred_spacing'
      ? [...new Set(issueCells(issue).map(cell => cell.day))].filter(day => day !== issue.day)
      : [];
    const links = relatedDates.map(day => `<button type="button" class="sw-phone-only" data-jump-day="${esc(day)}">${esc(dateLabel(day))}</button>`).join('');
    return `<article class="sw-warning ${accepted?'accepted':issue.severity==='hard'?'hard':''}" data-issue-id="${esc(issue.id||'')}" data-rule-code="${esc(issue.code)}"><div class="sw-warning-meta"><span>${accepted?'ACCEPTED':issue.severity==='hard'?'RULE EXCEPTION':'PREFERENCE'}</span>${issue.override?'<span class="sw-chip">Override</span>':''}${links}${primaryDate}</div><strong class="sw-warning-rule">${esc(ruleLabel(issue.code))}</strong>${issue.name?`<span class="sw-warning-person">${esc(issue.name)}</span>`:''}<p>${esc(issue.message||issue.code)}</p><button type="button" class="sw-review-action" ${accepted?'data-restore-issue':'data-accept-issue'}="${esc(issue.id||'')}">${accepted?'Restore warning':'Accept exception'}</button></article>`;
  }
  function renderWarnings() {
    const issues=state.report?.issues||[],active=issues.filter(issue=>!isAccepted(issue)),accepted=issues.filter(isAccepted);
    $('warningMetric').textContent=active.length;$('warningsTabCount').textContent=active.length;$('acceptedExceptionsCount').textContent=accepted.length;
    const hard = active.filter(issue => issue.severity === 'hard').length;
    const soft = active.length - hard;
    $('phoneWarningSummary').textContent = active.length ? `${hard} mandatory · ${soft} ${soft === 1 ? 'preference' : 'preferences'}` : '';
    const filtered=active.filter(matchesWarningFilter);
    $('warningsList').innerHTML=filtered.length?filtered.map(issue=>warningCard(issue)).join(''):`<p class="sw-empty">${active.length?'No outstanding warnings match this filter.':accepted.length?'All current exceptions have been accepted.':'No outstanding rule warnings.'}</p>`;
    $('acceptedWarningsList').innerHTML=accepted.length?accepted.map(issue=>warningCard(issue,true)).join(''):'<p class="sw-note">No accepted exceptions for this version.</p>';
    const selected=$('warningRule').value,counts=new Map();
    for(const issue of filtered)if(issue.id)counts.set(issue.code,(counts.get(issue.code)||0)+1);
    $('warningRule').innerHTML='<option value="">Choose a rule…</option>'+[...counts].sort((a,b)=>ruleLabel(a[0]).localeCompare(ruleLabel(b[0]))).map(([code,count])=>`<option value="${esc(code)}"${code===selected?' selected':''}>${esc(ruleLabel(code))} (${count})</option>`).join('');
    reviewControls();
  }
  function acceptIssues(issues) {
    if(!state.reviewReady||state.busy||state.saving)return;
    const current=issues.filter(issue=>issue.id&&!isAccepted(issue));if(!current.length)return;
    current.forEach(issue=>state.accepted.add(issue.id));setDirty();renderWarnings();markIssues();
    message(`${current.length} exception${current.length===1?'':'s'} accepted. Save a draft or publish to keep this review.`,'success');
  }
  function restoreIssues(ids) {
    if(!state.reviewReady||state.busy||state.saving)return;
    ids.forEach(id=>state.accepted.delete(id));setDirty();renderWarnings();markIssues();message('Warnings restored. Save a draft or publish to keep this review.');
  }
  function activateTab(name) {
    if (phoneLayout.matches) phoneTab = name;
    if (name !== 'Roster') desktopTab = name;
    $('panelRoster').hidden = phoneLayout.matches && name !== 'Roster';
    $('workspaceInspector').hidden = phoneLayout.matches && name === 'Roster';
    root.querySelectorAll('[role=tab]').forEach(tab=>{const active=tab.dataset.tab===name;tab.setAttribute('aria-selected',String(active));tab.tabIndex=active?0:-1;});
    ['Balance','Constraints','Warnings'].forEach(n=>$(`panel${n}`).hidden=n!==name);
  }
  function showPhoneSetup(open) {
    root.classList.toggle('sw-setup-open', open);
    $('phoneSetupButton').setAttribute('aria-expanded', String(open));
  }
  function applyResponsiveLayout() {
    surgeonPicker.close();
    const phone = phoneLayout.matches;
    const slots = [
      ['workspacePeriod', 'phonePeriodHost', 'desktopPeriodHost'],
      ['scheduleStatus', 'phoneStatusHost', 'desktopStatusHost'],
      ['workspaceMetrics', 'phoneMetricsHost', 'desktopMetricsHost'],
      ['workspaceTabs', 'phoneTabsHost', 'desktopTabsHost'],
      ['surgeonFilterField', 'phoneFilterHost', 'desktopFilterHost'],
      ['exportExcelButton', 'phoneExportHost', 'desktopExportHost'],
      ['exportRequestsButton', 'phoneExportHost', 'desktopExportHost'],
    ];
    for (const [id, phoneHost, desktopHost] of slots) {
      const target = $(phone ? phoneHost : desktopHost);
      if ($(id).parentElement !== target) target.append($(id));
    }
    const panel = $('panelRoster');
    if (phone) panel.setAttribute('role', 'tabpanel');
    else panel.removeAttribute('role');
    panel.setAttribute('aria-labelledby', phone ? 'tabRoster' : 'rosterTitle');
    $('rosterScroll').tabIndex = phone ? -1 : 0;
    $('rosterScroll').setAttribute('aria-label', phone ? 'Editable daily schedule' : 'Editable monthly schedule');
    activateTab(phone ? phoneTab : desktopTab);
    surgeonPicker.enhance($('priorEditor'));
    renderRoster();
  }
  async function validate() {
    if(!state.context)return null;
    clearTimeout(state.validationTimer);const token=++state.validationToken,contextToken=state.contextToken,revision=state.revision;
    state.reviewReady=false;reviewControls();$('validationMetric').textContent='Checking…';
    try {
      const result=await api('/api/scheduling/validate',{...monthParts(),schedule:clone(state.schedule),preassignments:generationLocks(),manual_assignments:clone(state.manual),accepted_exceptions:[...state.accepted],prior_last_two:priorPayload(),confirmed_empty:$('priorConfirmedEmpty').checked});
      if(token!==state.validationToken||contextToken!==state.contextToken||revision!==state.revision)return null;
      const report=result.report||result; renderReport(report);$('validationMetric').textContent='Up to date';return report;
    } catch(error) { if(token===state.validationToken&&contextToken===state.contextToken){$('validationMetric').textContent='Check failed';$('balanceUpdateStatus').textContent='Current totals shown; rule check failed.';message(`Validation failed: ${error.message}`,'error');} throw error; }
  }
  function changed() { state.reviewReady=false;reviewControls();state.revision++;state.optimization=null;$('optimizationStatus').hidden=true;updateLiveBalance();setDirty();$('validationMetric').textContent='Pending';clearTimeout(state.validationTimer);state.validationTimer=setTimeout(()=>validate().catch(()=>{}),450); }
  async function loadMonth() {
    if(state.busy||state.saving)return;
    if(state.dirty&&!window.confirm('Discard the unsaved schedule changes and open this month?')){restoreMonthInput();return;}
    const parts=selectedMonthParts();if(!parts.year||parts.month<1||parts.month>12){message('Choose a valid month.','error');return;}
    root.classList.remove('sw-month-error');
    state.levelLocks.clear();
    const token=++state.contextToken;state.validationToken++;clearTimeout(state.validationTimer);state.context=null;state.reviewReady=false;availabilityControls();message('Loading month…');
    try {
      const query = new URLSearchParams(parts);
      const requestedVersion = initialQuery.get('version_id');
      if (requestedVersion) query.set('version_id', requestedVersion);
      initialQuery.delete('version_id');
      const context=await api('/api/scheduling/context?' + query);
      if(token!==state.contextToken)return;
      state.context={...context,year:parts.year,month:parts.month};state.accepted=new Set(context.accepted_exceptions||context.report?.accepted_exceptions||[]);state.schedule=normalize(context.schedule||{});state.locks=normalizeLocks(context.preassignments||{});state.levelLocks.clear();state.manual={};state.optimization=null;state.version=context.selected_version??context.version??null;
      const selected=(context.versions||[]).find(v=>String(v.version)===String(state.version));state.published=!!(selected?.published||context.published);state.revision++;
      $('versionName').value=selected?.version_name||context.version_name||'';$('overwriteVersion').checked=false;
      $('rosterTitle').textContent=monthLabel();$('rosterSubtitle').textContent=`${context.days?.length||0} days · edit any assignment · lock to preserve on generation`;
      $('surgeonFilter').innerHTML='<option value="">All surgeons</option>'+(context.surgeons||[]).map(s=>`<option value="${esc(s.id)}">${esc(s.name)}</option>`).join('');
      if (phoneLayout.matches) activateTab('Roster');
      renderVersions();renderPrior();renderCredits();renderConstraints();renderRoster();setDirty(false);renderReport(context.report||{});message('');
      availabilityControls();await validate();
    } catch(error) {
      if (token !== state.contextToken) return;
      message(error.message,'error');
      if (!state.context) {
        root.classList.add('sw-month-error');
        if (phoneLayout.matches) activateTab('Roster');
        renderRoster();
        $('rosterEmpty').textContent='The month could not be loaded. Check the connection and try Open month again.';
      }
    }
  }
  const importDialog = $('importDialog');
  let importRequest = null;
  let preview = null;
  let nameMatches = Object.create(null);

  function resetImportChoices() {
    $('importChoices').reset();
    $('importChoices').hidden = true;
    $('importShiftField').hidden = true;
    $('importShift').disabled = true;
    $('importNames').replaceChildren();
    nameMatches = Object.create(null);
  }

  function clearImport() {
    importRequest?.abort();
    importRequest = null;
    preview = null;
    $('applyImport').disabled = true;
    $('importPreview').hidden = true;
    $('importPreview').replaceChildren();
    $('importStatus').textContent = '';
    $('importStatus').className = '';
  }
  $('importButton').addEventListener('click', () => {
    const selected = selectedMonthParts();
    if (selected.year !== state.context.year || selected.month !== state.context.month) {
      message('Choose Open month before importing a call list for the selected month.', 'error');
      return;
    }
    $('importTitle').textContent = `Import call list · ${monthLabel()}`;
    $('importTemplate').href = $('importTemplate').dataset.url + '?' + new URLSearchParams(monthParts());
    $('importNotice').textContent = (state.dirty ? 'Loading will replace your unsaved changes. ' : '') +
      'This replaces the working roster. Saved versions stay unchanged. Review the schedule and choose Save draft to keep it.';
    importDialog.showModal();
  });
  $('closeImport').onclick = $('cancelImport').onclick = () => importDialog.close();
  importDialog.addEventListener('close', () => {
    clearImport();
    $('importFile').value = '';
    resetImportChoices();
  });
  $('importFile').addEventListener('change', () => {
    resetImportChoices();
    readImportFile();
  });
  $('importChoices').addEventListener('submit', event => {
    event.preventDefault();
    for (const select of $('importNames').querySelectorAll('select')) {
      nameMatches[select.dataset.name] = select.value;
    }
    readImportFile();
  });
  $('importShift').addEventListener('change', () => {
    clearImport();
    $('importNames').replaceChildren();
    $('importStatus').textContent = 'Update the preview to use the selected shift.';
  });

  async function readImportFile() {
    clearImport();
    const input = $('importFile');
    const file = input.files[0];
    if (!file) return;
    const controller = new AbortController();
    importRequest = controller;
    $('importStatus').textContent = 'Reading assignments…';
    const form = new FormData();
    for (const [key, value] of Object.entries(monthParts())) form.set(key, value);
    form.set('file', file);
    form.set('shift', $('importShift').value);
    form.set('name_matches', JSON.stringify(nameMatches));
    try {
      const result = await api(input.dataset.url, form, {signal:controller.signal});
      if (controller.signal.aborted) return;
      $('importNames').replaceChildren();
      if (result.needs_shift) {
        $('importChoices').hidden = false;
        $('importShiftField').hidden = false;
        $('importShift').disabled = false;
        $('importShift').required = true;
        $('importStatus').textContent = 'The schedule has one slot per duty each day. Choose the 1A and 1B shift to keep.';
        $('importShift').focus();
        return;
      }
      if (result.unmatched?.length) {
        $('importChoices').hidden = false;
        $('importStatus').textContent = 'Match these names to surgeons in the directory to preview the call list.';
        for (const match of result.unmatched) {
          const label = document.createElement('label');
          label.className = 'sw-field';
          label.textContent = `${match.name} · ${dateLabel(match.date)} ${match.level}`;
          const select = document.createElement('select');
          select.dataset.name = match.key;
          select.className = 'form-control';
          select.required = true;
          select.add(new Option('Choose surgeon', ''));
          const candidates = state.context.surgeons.filter(s => !match.candidates.length || match.candidates.includes(s.id));
          candidates.sort((a, b) => a.name.localeCompare(b.name));
          for (const person of candidates) {
            select.add(new Option(person.name, String(person.id)));
          }
          label.append(select);
          $('importNames').append(label);
        }
        $('importNames').querySelector('select').focus();
        return;
      }
      $('importChoices').hidden = $('importShift').disabled;
      const rows = state.context.days.map(day => {
        const cells = levels.map(level => {
          const id = result.schedule[day][level];
          if (id != null && !surgeon(id)) throw new Error('The surgeon list has changed. Reopen the month and try again.');
          return `<td>${id == null ? '—' : esc(surgeon(id).name)}</td>`;
        });
        return `<tr><th scope="row">${dateLabel(day)}</th>${cells.join('')}</tr>`;
      });
      const missing = state.context.days.length - result.dates;
      $('importStatus').textContent = `${result.assignments} assignments · ${result.dates} of ${rows.length} dates in file.` +
        (missing ? ' Missing dates will be blank.' : '') +
        (result.missing_levels.length ? ` Missing columns will be blank (${result.missing_levels.join(', ')}).` : '');
      $('importPreview').innerHTML = `<table aria-label="Imported call list"><thead><tr><th>Date</th>${levels.map(l => `<th>${l}</th>`).join('')}</tr></thead><tbody>${rows.join('')}</tbody></table>`;
      $('importPreview').hidden = false;
      preview = result.schedule;
      $('applyImport').disabled = false;
    } catch (error) {
      if (controller.signal.aborted) return;
      $('importStatus').className = 'error';
      $('importStatus').textContent = error.message;
    }
  }
  $('applyImport').addEventListener('click', () => {
    if (!preview || state.busy || state.saving) return;
    if (state.dirty && !window.confirm('Replace unsaved schedule changes with this call list?')) return;
    state.schedule = preview;
    importDialog.close();
    state.version = null;
    state.published = false;
    state.levelLocks.clear();
    state.locks = normalizeLocks(state.context.preassignments);
    state.manual = {};
    state.accepted.clear();
    state.optimization = null;
    $('versionName').value = `${monthLabel()} import`;
    $('surgeonFilter').value = '';
    renderVersions();
    renderReport({});
    if (phoneLayout.matches) {
      activateTab('Roster');
      showPhoneSetup(false);
      phoneDay = state.context.days.find(day => levels.some(level => state.schedule[day][level]));
    }
    renderRoster();
    changed();
    message('Call list loaded. Review assignments and warnings, then choose Save draft to keep this version.', 'success');
  });

  async function loadVersion(version) {
    if(state.busy||state.saving)return;
    if(state.dirty&&!window.confirm('Discard unsaved changes and load the selected version?')){$('versionSelect').value=state.version??'';return;}
    const token=++state.contextToken;state.validationToken++;state.busy=true;availabilityControls();
    try {
      const data=version?await api(`/load_schedule_version?${new URLSearchParams({...monthParts(),version})}`):{schedule:{}};
      if(token!==state.contextToken)return;
      state.levelLocks.clear();
      state.locks = normalizeLocks(state.context.preassignments);
      state.schedule=normalize(data.schedule||data.schedule_data||{});state.accepted=new Set(data.accepted_exceptions||data.report?.accepted_exceptions||[]);state.manual={};state.optimization=null;state.version=version?Number(version):null;
      const selected=(state.context.versions||[]).find(v=>String(v.version)===String(version));state.published=!!data.published;$('versionName').value=data.name||selected?.version_name||selected?.name||'';$('overwriteVersion').checked=false;state.revision++;renderVersions();renderRoster();setDirty(false);await validate();
    }catch(error){if(token===state.contextToken){message(error.message,'error');$('versionSelect').value=state.version??'';}}finally{if(token===state.contextToken){state.busy=false;availabilityControls();}}
  }
  function generationPayload(seconds) {
    if(!state.context||state.busy||state.saving||state.levelLocks.size===levels.length)return;
    const priors=priorPayload(),missing=state.context.prior?.missing_dates||[];
    if(state.context.prior?.needs_confirmation&&!$('priorConfirmedEmpty').checked&&['m1','m2'].some(k=>(!missing.length||missing.includes(state.context.prior.dates?.[k]))&&!Object.keys(priors[k]).length)) {
      $('backgroundDialog').close();
      if (phoneLayout.matches) showPhoneSetup(true);
      $('priorDetails').open=true;message('Review the previous month first: enter the missing calls or confirm those dates had no calls.','error');$('priorDetails').scrollIntoView({behavior:'smooth',block:'center'});return;
    }
    return {...monthParts(), time_limit_seconds: Number(seconds), allow_empty: true,
      preassignments: generationLocks(), prior_last_two: priors, confirmed_empty: $('priorConfirmedEmpty').checked};
  }
  async function generate() {
    const payload = generationPayload($('solveSeconds').value);
    if (!payload) return;
    if(state.dirty&&!window.confirm('Generate a new schedule? Locked assignments will stay; other unsaved assignments may change.'))return;
    const controller = new AbortController();
    state.generation = controller;
    state.busy = true;
    availabilityControls();
    message('');
    $('solveProgress').hidden = false;
    $('solveStage').textContent = 'Starting generation…';
    try {
      const job = await api('/start_solve', payload, {
        signal: controller.signal,
        onProgress(progress) {
          if (!controller.signal.aborted) {
            $('solveStage').textContent = String(progress?.stage || 'Optimizing the schedule…').replace(/_/g, ' ');
          }
        },
      });
      if (controller.signal.aborted) return;
      if (job.status === 'cancelled') {
        message('Generation stopped. Your current schedule is unchanged.');
        return;
      }
      if (job.status !== 'done' || !job.report || !state.context.days.every(day => job.solution?.[day])) {
        throw new Error(job.errors?.join(' ') || 'The server did not return a complete schedule. Please try again.');
      }
      state.schedule = normalize(job.solution);
      state.accepted = new Set();
      state.manual = {};
      state.report = job.report;
      state.optimization = state.report.stages ? clone(state.report) : (state.report.optimization || null);
      state.revision++;
      state.version = null;
      state.published = false;
      $('versionName').value = '';
      renderVersions();
      renderRoster();
      setDirty();
      renderReport(state.report);
      $('validationMetric').textContent = 'Up to date';
      message('Schedule generated. Review balance and warnings, then save a draft or publish.', 'success');
      if (phoneLayout.matches) activateTab('Roster');
    } catch (error) {
      if (controller.signal.aborted) return;
      controller.abort();
      const reason = error instanceof TypeError || error instanceof SyntaxError
        ? 'The connection was interrupted. Please try again.' : error.message;
      message(`Generation could not be completed. ${reason} Your current schedule is unchanged.`, 'error');
    } finally {
      state.generation = null;
      state.busy = false;
      $('solveProgress').hidden = true;
      availabilityControls();
    }
  }
  function stopSolve() {
    if (!state.generation) return;
    state.generation.abort();
    message('Generation stopped. Your current schedule is unchanged.');
  }
  async function save(publish=false) {
    if(!state.context||state.busy||state.saving)return;
    state.saving=true;availabilityControls();
    try {
      const revision=state.revision,report=await validate();if(!report)throw new Error('The schedule changed during validation. Review it and save again.');
      if(publish){
        const c=report.coverage||{},issues=(report.issues||[]).filter(issue=>!isAccepted(issue)),accepted=(report.issues||[]).filter(isAccepted);
        $('publishReviewText').textContent=`${monthLabel()}: ${c.filled??'—'} of ${c.required??'—'} required duties covered; ${issues.length} outstanding warnings; ${accepted.length} accepted exceptions. You can publish with these exceptions.`;
        $('publishReviewWarnings').innerHTML=issues.slice(0,12).map(i=>`<article class="sw-warning ${i.severity==='hard'?'hard':''}"><p>${esc(i.message||i.code)}</p></article>`).join('')+(issues.length>12?`<p class="sw-note">${issues.length-12} further warnings are listed in the Warnings panel.</p>`:'');
        if(accepted.length)$('publishReviewWarnings').insertAdjacentHTML('beforeend',`<details class="sw-details"><summary>${accepted.length} accepted exceptions</summary>${accepted.map(issue=>`<p>${esc(issue.name?issue.name+': ':'')}${esc(issue.message||issue.code)}</p>`).join('')}</details>`);
        const dialog=$('publishDialog');const approved=await new Promise(resolve=>{dialog.addEventListener('close',()=>resolve(dialog.returnValue==='publish'),{once:true});dialog.showModal();});if(!approved)return;
      }
      const overwrite = $('overwriteVersion').checked && (publish || !state.published)
        ? state.context.versions.find(v => v.version === state.version) : null;
      const data=await api('/save_schedule_version',{...monthParts(),schedule:clone(state.schedule),publish,version_name:$('versionName').value.trim(),overwrite_version:overwrite?.version,overwrite_id:overwrite?.version_id,preassignments:generationLocks(),manual_assignments:clone(state.manual),accepted_exceptions:[...state.accepted],prior_last_two:priorPayload(),confirmed_empty:$('priorConfirmedEmpty').checked});
      state.accepted=new Set(data.accepted_exceptions||data.report?.accepted_exceptions||[...state.accepted]);if(data.report)renderReport(data.report);
      state.version=data.version;state.published=!!data.published;$('versionName').value=data.version_name||`Version ${data.version}`;
      const versions=state.context.versions||[];if(publish)versions.forEach(v=>v.published=false);const index=versions.findIndex(v=>Number(v.version)===Number(data.version));const item={version:data.version,version_id:data.version_id,version_name:$('versionName').value,published:state.published};if(index>=0)versions[index]=item;else versions.push(item);state.context.versions=versions;renderVersions();$('overwriteVersion').checked=false;if(revision===state.revision)setDirty(false);message(publish?'Published successfully. This is now the public call list for the month.':'Draft saved to Supabase. The public call list is unchanged.','success');
    }catch(error){message(error.message,'error');}finally{state.saving=false;availabilityControls();}
  }
  async function savePrior(){
    if(state.busy||state.saving)return;const token=state.contextToken;state.saving=true;availabilityControls();
    try{const result=await api('/save_prior_last_two',{...monthParts(),...priorPayload(),confirmed_empty:$('priorConfirmedEmpty').checked});if(token!==state.contextToken)return;if(result.prior){state.context.prior=result.prior;renderPrior();}else{state.context.prior.corrections=priorPayload();state.priorDirty={m1:{},m2:{}};state.context.prior.needs_confirmation=false;$('priorStatus').textContent='Ready';$('priorStatus').className='sw-chip good';}state.optimization=null;state.revision++;await validate();message('Previous-month check saved.','success');}
    catch(error){if(token===state.contextToken)message(error.message,'error');}finally{if(token===state.contextToken){state.saving=false;availabilityControls();}}
  }
  async function saveCredits(){
    if(state.busy||state.saving)return;const credits={};for(const input of root.querySelectorAll('[data-credit-id]')){if(!input.checkValidity()){input.reportValidity();return;}credits[input.dataset.creditId]={call_credit:Number(input.value)};}const token=state.contextToken;state.saving=true;availabilityControls();
    try{await api('/save_surgeon_call_credits',{credits});if(token!==state.contextToken)return;for(const s of state.context.surgeons||[])s.manual_call_credit=credits[s.id]?.call_credit??s.manual_call_credit;state.optimization=null;state.revision++;await validate();message('Shared manual adjustments saved and balance updated.','success');}
    catch(error){if(token===state.contextToken)message(error.message,'error');}finally{if(token===state.contextToken){state.saving=false;availabilityControls();}}
  }
  async function exportExcel(event) {
    if (!state.context || state.busy || state.saving) return;
    const button = event.currentTarget;
    const matrix = button === $('exportRequestsButton');
    const {year, month} = monthParts();
    const form = new FormData();
    form.set('year', String(year));
    form.set('month', String(month));
    form.set('csrf_token', csrf);
    if (!matrix) {
      const schedule = {};
      for (const [day, row] of Object.entries(state.schedule)) {
        schedule[day] = {};
        for (const level of levels) {
          const value = row[level];
          schedule[day][level] = value == null ? null : (surgeon(value)?.name ?? value);
        }
      }
      form.set('schedule_json', JSON.stringify(schedule));
    }
    button.disabled = true;
    try {
      const response = await fetch(button.dataset.url, {
        method: 'POST', credentials: 'same-origin', headers: {'X-CSRFToken': csrf}, body: form,
      });
      const type = response.headers.get('content-type') || '';
      if (!response.ok || response.redirected || type.includes('text/html') || type.includes('application/json')) {
        throw new Error('The Excel file could not be created. Check your administrator session and try again.');
      }
      const blob = await response.blob();
      if (!blob.size) throw new Error('The server returned an empty export.');
      const url = URL.createObjectURL(blob);
      const link = document.createElement('a');
      const mm = String(month).padStart(2, '0');
      link.href = url;
      link.download = matrix ? `requests_matrix_${year}_${mm}.xlsx` : `call-list-${year}-${mm}.xlsx`;
      document.body.appendChild(link);
      link.click();
      link.remove();
      setTimeout(() => URL.revokeObjectURL(url), 1000);
      message('Excel export downloaded.', 'success');
    } catch (error) {
      message(error.message, 'error');
    } finally {
      availabilityControls();
    }
  }
  $('rosterTable').addEventListener('change',event=>{const el=event.target.closest('select[data-day]');if(!el)return;const {day,level}=el.dataset,value=el.value?Number(el.value):null;invalidateCellAcceptance(day,level);(state.schedule[day]??={})[level]=value;(state.manual[day]??={})[level]=value??-1;if(Object.hasOwn(state.locks[day]||{},level))state.locks[day][level]=value??-1;changed();renderRoster();});
  $('rosterTable').addEventListener('click', event => {
    const button = event.target.closest('[data-lock-day]');
    if (!button) return;
    const {lockDay:day, lockLevel:level} = button.dataset;
    if (Object.hasOwn(state.locks[day] || {}, level)) {
      delete state.locks[day][level];
      if (!Object.keys(state.locks[day]).length) delete state.locks[day];
    } else {
      (state.locks[day] ??= {})[level] = state.schedule[day]?.[level] ?? -1;
    }
    changed();
    renderRoster();
    $('rosterTable').querySelector(`[data-lock-day="${CSS.escape(day)}"][data-lock-level="${CSS.escape(level)}"]`)?.focus({preventScroll:true});
  });
  $('manageVersions').addEventListener('click', () => {
    $('versionMessage').textContent = '';
    renderVersionList();
    $('versionDialog').showModal();
  });
  $('closeVersions').addEventListener('click', () => $('versionDialog').close());
  $('versionList').addEventListener('click', event => {
    const button = event.target.closest('[data-delete-version]');
    if (button) deleteVersion(Number(button.dataset.deleteVersion));
  });
  root.addEventListener('click', event => {
    const button = event.target.closest('[data-level-lock], #toggleAllLevels');
    if (button) changeLevelLocks(button);
  });
  $('clearLocksButton').addEventListener('click',()=>{if(!state.levelLocks.size&&!Object.keys(state.locks).length)return;if(window.confirm('Clear all generation locks? The current assignments will remain visible.')){state.locks={};state.levelLocks.clear();changed();renderRoster();}});
  $('priorEditor').addEventListener('change',event=>{
    const el=event.target.closest('[data-prior]');
    if(!el)return;
    const {prior,priorLevel,pickerDay}=el.dataset;
    state.priorDirty[prior][priorLevel]=el.value?Number(el.value):null;
    if (priorLevel==='1A'||priorLevel==='Urology') {
      const column=level=>$('prior-'+prior+'-'+level);
      const mirror=column('1B');
      mirror.innerHTML=options('1B',mirror.value,pickerDay,{'1A':column('1A').value,Urology:column('Urology').value});
      surgeonPicker.sync(mirror);
    }
    changed();
  });
  $('priorConfirmedEmpty').addEventListener('change',changed);
  $('scheduleMonth').addEventListener('change', () => {
    if (phoneLayout.matches) loadMonth();
    else if (state.context) message(`Choose Open month to switch. You are still editing ${monthLabel()}.`);
  });
  $('phoneSetupButton').addEventListener('click', () => {
    const open = !root.classList.contains('sw-setup-open');
    showPhoneSetup(open);
    if (open) $('workspaceSetup').scrollIntoView({block:'start'});
  });
  $('closePhoneSetup').addEventListener('click', () => {
    showPhoneSetup(false);
    $('phoneSetupButton').focus();
  });
  $('phoneCalendar').addEventListener('click', event => {
    const date = event.target.closest('[data-phone-day]');
    if (date) showPhoneDay(date.dataset.phoneDay, true);
  });
  $('phonePreviousDay').addEventListener('click', () => stepPhoneDay(-1));
  $('phoneNextDay').addEventListener('click', () => stepPhoneDay(1));
  $('showPhoneMonth').addEventListener('click', () => {
    $('phoneMonth').open = true;
    $('phoneMonth').querySelector('summary').focus({preventScroll:true});
    $('phoneMonth').scrollIntoView({block:'start'});
  });
  $('dismissWorkspaceMessage').addEventListener('click', () => message(''));
  $('surgeonFilter').addEventListener('change',highlight);$('loadMonthButton').addEventListener('click',loadMonth);$('versionSelect').addEventListener('change',event=>loadVersion(event.target.value));$('generateButton').addEventListener('click',generate);$('cancelSolveButton').addEventListener('click',stopSolve);$('saveDraftButton').addEventListener('click',()=>save(false));$('publishButton').addEventListener('click',()=>save(true));$('savePriorButton').addEventListener('click',savePrior);$('saveCreditsButton').addEventListener('click',saveCredits);$('warningFilter').addEventListener('change',renderWarnings);$('exportExcelButton').addEventListener('click',exportExcel);
  $('exportRequestsButton').addEventListener('click',exportExcel);
  for (const tab of $('workspaceTabs').querySelectorAll('[role=tab]')) {
    tab.addEventListener('click', () => activateTab(tab.dataset.tab));
    tab.addEventListener('keydown', event => {
      if (!['ArrowRight','ArrowLeft','Home','End'].includes(event.key)) return;
      event.preventDefault();
      const tabs = [...$('workspaceTabs').querySelectorAll('[role=tab]')]
        .filter(item => phoneLayout.matches || item.dataset.tab !== 'Roster');
      let index = tabs.indexOf(tab);
      if (event.key === 'Home') index = 0;
      else if (event.key === 'End') index = tabs.length - 1;
      else index = (index + (event.key === 'ArrowRight' ? 1 : tabs.length - 1)) % tabs.length;
      activateTab(tabs[index].dataset.tab);
      tabs[index].focus();
    });
  }
  $('warningRule').addEventListener('change',reviewControls);
  $('acceptRuleButton').addEventListener('click',()=>acceptIssues((state.report?.issues||[]).filter(issue=>issue.code===$('warningRule').value&&matchesWarningFilter(issue))));
  $('restoreExceptionsButton').addEventListener('click',()=>restoreIssues([...state.accepted]));
  $('panelWarnings').addEventListener('click',event=>{
    const accept=event.target.closest('[data-accept-issue]'),restore=event.target.closest('[data-restore-issue]'),jump=event.target.closest('[data-jump-day]');
    if(accept)acceptIssues((state.report?.issues||[]).filter(issue=>issue.id===accept.dataset.acceptIssue));
    else if(restore)restoreIssues([restore.dataset.restoreIssue]);
    else if(jump) {
      const day = jump.dataset.jumpDay;
      if (phoneLayout.matches) {
        activateTab('Roster');
        showPhoneDay(day, true);
      } else {
        root.querySelector(`tr[data-date="${CSS.escape(day)}"]`)?.scrollIntoView({behavior:'smooth',block:'center'});
      }
    }
  });
  window.addEventListener('beforeunload',event=>{if(state.dirty||state.busy){event.preventDefault();event.returnValue='';}});
  phoneLayout.addEventListener('change', applyResponsiveLayout);
  const background = window.setupBackgroundRuns({api, esc, generationPayload, monthLabel,
    canGenerate: () => !!state.context && !state.busy && !state.saving && state.levelLocks.size < levels.length});
  applyResponsiveLayout();
  loadMonth().then(() => { if (initialQuery.get('history') === '1') background.open(); });
})();
