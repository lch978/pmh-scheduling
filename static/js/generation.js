'use strict';
// Background runs have their own lifetime. No unload or dialog action cancels a run.
window.setupBackgroundRuns = function ({api, esc, generationPayload, monthLabel, canGenerate}) {
  const $ = id => document.getElementById(id);
  const dialog = $('backgroundDialog');
  const start = $('startBackground');
  const notice = $('backgroundMessage');
  const history = $('backgroundHistory');
  const dateFormat = new Intl.DateTimeFormat('en-GB', {
    timeZone: 'Asia/Hong_Kong', dateStyle: 'medium', timeStyle: 'short'
  });
  const mailLabels = {
    pending: 'Email pending', sending: 'Sending email', sent: 'Email sent', partial: 'Some emails failed',
    failed: 'Email failed', no_recipients: 'No email recipients', not_configured: 'Email sender unavailable'
  };
  let enabled = false, sending = false, timer, revision = 0, more;
  function displayJob(j) {
    const date = new Date(Date.UTC(j.year, j.month - 1, 1));
    const month = date.toLocaleDateString('en-GB', {month:'long',year:'numeric',timeZone:'UTC'});
    const elapsed = j.started && Math.max(0,(j.finished || Math.floor(Date.now()/1000)) - j.started);
    const time = elapsed == null ? '' : ' · ' + Math.floor(elapsed/60) + 'm ' + elapsed%60 + 's';
    const budget = j.seconds < 60 ? j.seconds + 's' : j.seconds / 60 + ' min';
    const submitted = dateFormat.format(j.submitted*1000) + ' HKT';
    const status = j.status.charAt(0).toUpperCase() + j.status.slice(1);
    let controls = '', detail = j.error || j.stage || '';
    if (j.status === 'completed') {
      const r = j.result;
      detail = `${r.filled}/${r.required} covered · ${r.hard} mandatory warning${r.hard === 1 ? '' : 's'} · Fairness ${r.fairness.toLowerCase()}`;
      if (j.version_id) {
        const query = new URLSearchParams({year:j.year,month:j.month,version_id:j.version_id});
        controls = `<a class="btn btn-ghost btn-sm" href="/schedule_workspace?${query}">Open ${j.published?'published':'draft'} v${j.version}</a>
          <a class="btn btn-ghost btn-sm" href="/schedule_versions/${j.version_id}/excel">Excel ↓</a>`;
      } else detail += ' · Version deleted';
    } else if (j.status === 'queued' || j.status === 'running') {
      controls = `<button type="button" class="btn btn-ghost btn-sm" data-cancel-job="${esc(j.id)}">Cancel run</button>`;
    }
    return `<article class="bg-job">
      <div class="bg-row"><strong>${esc(month)}</strong><span class="sw-chip ${j.status==='completed'?'good':j.status==='failed'?'warn':''}">${esc(status)}</span></div>
      <p>${esc(submitted)} · ${budget} limit${time}</p>
      ${detail ? '<p>'+esc(detail)+'</p>' : ''}
      <div class="bg-row"><small>${mailLabels[j.notification] || ''}</small><div>${controls}</div></div>
    </article>`;
  }
  function updateStart() {
    start.disabled = !enabled || sending || !canGenerate();
    start.textContent = sending ? 'Starting…' : 'Generate in background';
  }
  async function refresh(append=false) {
    const current = ++revision;
    clearTimeout(timer);
    try {
      const data = await api('/api/scheduling/jobs' + (append ? '?before='+encodeURIComponent(more) : ''));
      if (current !== revision || !dialog.open) return;
      enabled = data.enabled;
      const email = !enabled ? 'Background worker setup is incomplete.' :
        !data.mail_ready ? 'Email sender setup is incomplete. Check history for results.' :
        !data.recipients ? 'No recipients yet. Check history for results.' :
        `Completion and failure emails go to ${data.recipients} recipient${data.recipients === 1 ? '' : 's'}.`;
      $('backgroundMail').textContent = email;
      if (!append) history.innerHTML = '';
      history.insertAdjacentHTML('beforeend', data.jobs.map(displayJob).join(''));
      if (!history.children.length) history.innerHTML = '<p>No background runs yet.</p>';
      more = data.more;
      $('moreBackground').hidden = !more;
      if (!append && data.jobs.some(j=>['queued','running'].includes(j.status) || ['pending','sending'].includes(j.notification))) {
        timer = setTimeout(() => refresh(), 5000);
      }
    } catch (error) {
      if (current === revision) notice.textContent = error.message;
    } finally {
      updateStart();
    }
  }
  function open() {
    enabled = false;
    notice.textContent = '';
    $('backgroundMonth').textContent = monthLabel();
    $('backgroundSeconds').value = $('solveSeconds').value;
    $('backgroundScope').textContent = canGenerate()
      ? `${$('levelsToGenerate').textContent}. This run saves a new draft and preserves locked duties. Unlocked edits may change. The published list stays unchanged.`
      : 'Open a month and unlock at least one level to start a run.';
    updateStart();
    dialog.showModal();
    dialog.scrollTop = 0;
    refresh();
  }
  start.addEventListener('click', async () => {
    if (start.disabled) return;
    const payload = generationPayload($('backgroundSeconds').value);
    if (!payload) return;
    sending = true;
    updateStart();
    notice.textContent = 'Wait for confirmation before closing the page.';
    try {
      await api('/api/scheduling/jobs', payload);
      notice.textContent = 'Queued. You can close this page now. Return to Background runs to open the new draft.';
    } catch (error) {
      notice.textContent = error.message;
    } finally {
      sending = false;
      updateStart();
      await refresh();
    }
  });
  history.addEventListener('click', async event => {
    const button = event.target.closest('[data-cancel-job]');
    if (!button || !window.confirm('Cancel this run? No draft will be saved.')) return;
    button.disabled = true;
    try {
      await api('/api/scheduling/jobs/'+button.dataset.cancelJob+'/cancel', {});
      notice.textContent = 'Run cancelled.';
    } catch (error) {
      notice.textContent = error.message;
    }
    await refresh();
  });
  $('backgroundButton').addEventListener('click', open);
  $('setupBackground').addEventListener('click', open);
  $('closeBackground').addEventListener('click', () => dialog.close());
  $('refreshBackground').addEventListener('click', () => refresh());
  $('moreBackground').addEventListener('click', () => refresh(true));
  dialog.addEventListener('close', () => { ++revision; clearTimeout(timer); });
  return {open};
};
