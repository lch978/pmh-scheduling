(() => {
  'use strict';
  const page = document.getElementById('requestCalendar');
  if (!page) return;
  const $ = id => document.getElementById(id);
  const initial = JSON.parse($('requestCalendarState').textContent);
  const labels = initial.labels;
  const shortLabels = {unavailable: 'Off', no_call: 'No call', study_leave: 'Study', automatic: 'Auto'};
  const state = {
    month: initial.month,
    cohort: initial.cohort,
    type: 'unavailable',
    dates: new Set(),
    rangeAnchor: null,
    inputError: '',
    availability: null,
    loading: null,
    etag: null,
    refreshTimer: null,
    versions: initial.versions,
    addBase: null,
    removeBase: null,
    conflict: null,
    savingAction: null,
  };
  const dayMs = 86400000;
  const fromDate = value => new Date(`${value}T00:00:00Z`);
  const monthDate = month => fromDate(`${month}-01`);
  const isoDay = date => date.toISOString().slice(0, 10);
  const dayFormat = new Intl.DateTimeFormat('en-GB', {day: 'numeric', month: 'short', timeZone: 'UTC'});
  const fullDayFormat = new Intl.DateTimeFormat('en-GB', {weekday: 'short', day: 'numeric', month: 'short', year: 'numeric', timeZone: 'UTC'});
  const monthFormat = new Intl.DateTimeFormat('en-GB', {month: 'long', year: 'numeric', timeZone: 'UTC'});
  let saved = [];
  let automaticEntries = [];
  const automatic = new Map();
  function setPersonalRequests(personal) {
    saved = Object.entries(personal.events).flatMap(([kind, ranges]) => ranges.map(range => ({kind, ...range})));
    automaticEntries = personal.automatic;
    automatic.clear();
    for (const entry of automaticEntries) {
      if (!automatic.has(entry.date)) automatic.set(entry.date, []);
      automatic.get(entry.date).push(entry);
    }
    state.versions = personal.versions;
  }
  setPersonalRequests(initial);

  function moveMonth(month, offset) {
    const first = monthDate(month);
    first.setUTCMonth(first.getUTCMonth() + offset);
    return isoDay(first).slice(0, 7);
  }

  function relativeDay(day, offset) {
    return isoDay(new Date(fromDate(day).getTime() + offset * dayMs));
  }

  function dateRange(start, end) {
    const first = fromDate(start).getTime();
    const length = Math.round((fromDate(end).getTime() - first) / dayMs) + 1;
    // A range should fit in the same request body as the individual-day editor.
    if (!Number.isSafeInteger(length) || length < 1 || length > 50000) return null;
    return Array.from({length}, (_, index) => isoDay(new Date(first + index * dayMs)));
  }

  function dayLabel(day) {
    return dayFormat.format(fromDate(day));
  }

  function rangeLabel(start, end) {
    if (start === end) return dayLabel(start);
    if (start.slice(0, 7) === end.slice(0, 7)) return `${Number(start.slice(8))}–${dayLabel(end)}`;
    if (start.slice(0, 4) === end.slice(0, 4)) return `${dayLabel(start)} – ${dayLabel(end)}`;
    return `${dayLabel(start)} ${start.slice(0, 4)} – ${dayLabel(end)} ${end.slice(0, 4)}`;
  }

  function savedOn(day) {
    return saved.filter(range => range.start <= day && day <= range.end);
  }

  function automaticDraft() {
    const dates = new Set();
    if (state.type === 'no_call') return dates;
    for (const day of state.dates) {
      if (day === '0001-01-01' || savedOn(day).some(range => range.kind === state.type)) continue;
      const before = relativeDay(day, -1);
      if (!state.dates.has(before) && !automatic.has(before) &&
          !savedOn(before).some(range => range.kind !== 'no_call')) dates.add(before);
    }
    return dates;
  }

  function cohortDay(day) {
    return state.availability?.days?.[day]?.[state.cohort];
  }

  function isClosed(day) {
    return day.slice(0, 7) === initial.closedMonth;
  }

  function decorateCalendar(draftAutomatic) {
    for (const tile of $('rqMonthGrid').querySelectorAll('[data-calendar-day]')) {
      const day = tile.dataset.calendarDay;
      const selected = state.dates.has(day);
      const recorded = savedOn(day);
      const auto = automatic.has(day);
      const automaticDraftDay = draftAutomatic.has(day);
      const button = tile.querySelector('[data-select-date]');
      const count = tile.querySelector('[data-check-date]');
      const group = cohortDay(day);
      const holiday = state.availability?.holidays?.[day];
      const fullDate = fullDayFormat.format(fromDate(day));
      let kind = recorded.find(range => range.kind !== 'no_call')?.kind || recorded[0]?.kind;
      if (selected) kind = state.type;
      else if (!kind && (auto || automaticDraftDay)) kind = 'automatic';

      tile.classList.toggle('is-selected', selected);
      tile.classList.toggle('is-auto-draft', automaticDraftDay);
      tile.classList.toggle('is-holiday', Boolean(holiday));
      tile.classList.toggle('is-today', day === initial.today);
      button.disabled = !initial.surgeonId || isClosed(day);
      button.setAttribute('aria-pressed', String(selected));
      const mark = button.querySelector('.rq-day-mark');
      mark.hidden = !kind;
      mark.className = `rq-day-mark${kind ? ` rq-${kind === 'automatic' ? 'no_call rq-automatic' : kind}` : ''}`;
      mark.querySelector('.rq-mark-full').textContent = kind === 'automatic' ? 'Auto no call' : labels[kind] || '';
      mark.querySelector('.rq-mark-short').textContent = shortLabels[kind] || '';
      button.querySelector('.rq-ph').hidden = !holiday;
      const descriptions = [fullDate];
      if (holiday) descriptions.push(holiday);
      if (kind) descriptions.push(mark.querySelector('.rq-mark-full').textContent);
      if (isClosed(day)) descriptions.push('Requests closed');
      button.setAttribute('aria-label', descriptions.join(', '));

      count.disabled = !group?.total_count;
      count.textContent = group?.total_count ? `${group.available_count}/${group.total_count}` : '–';
      count.classList.toggle('is-low', Boolean(group?.total_count && group.available_count / group.total_count <= 0.4));
      count.setAttribute('aria-label', group?.total_count
        ? `${group.available_count} of ${group.total_count} available on ${fullDate}`
        : `Availability for ${fullDate}`);
    }
  }

  function buildCalendar() {
    const first = `${state.month}-01`;
    const next = `${moveMonth(state.month, 1)}-01`;
    const head = monthDate(state.month).getUTCDay();
    const days = Math.round((fromDate(next) - fromDate(first)) / dayMs);
    const gridDays = Math.ceil((head + days) / 7) * 7;
    const tiles = [];
    for (let offset = -head; offset < gridDays - head; offset++) {
      const day = relativeDay(first, offset);
      const dayNumber = fromDate(day).getUTCDate();
      const weekday = fromDate(day).getUTCDay();
      const weekend = weekday === 0 || weekday === 6 ? ' is-weekend' : '';
      if (offset < 0 || offset >= days) {
        tiles.push(`<div class="rq-day is-other-month${weekend}" aria-hidden="true"><span>${dayNumber}</span></div>`);
      } else {
        tiles.push(`<div class="rq-day${weekend}" data-calendar-day="${day}">
          <button type="button" class="rq-select-day" data-select-date="${day}">
            <time datetime="${day}">${dayNumber}</time><span class="rq-ph" hidden>PH</span>
            <span class="rq-day-mark" hidden><span class="rq-mark-full"></span><span class="rq-mark-short"></span></span>
          </button>
          <button type="button" class="rq-day-count" data-check-date="${day}" disabled>–</button>
        </div>`);
      }
    }
    $('rqMonthGrid').innerHTML = tiles.join('');
    $('rqMonthGrid').setAttribute('aria-label', monthFormat.format(monthDate(state.month)));
  }

  function selectedDays() {
    return [...state.dates].sort();
  }

  function isContiguous(days) {
    if (!days.length) return false;
    const span = (fromDate(days.at(-1)) - fromDate(days[0])) / dayMs;
    return span + 1 === days.length;
  }

  function setDateInputs() {
    const days = selectedDays();
    const contiguous = isContiguous(days);
    $('rqFrom').value = contiguous ? days[0] : '';
    $('rqThrough').value = contiguous ? days.at(-1) : '';
  }

  function renderReview(draftAutomatic) {
    const days = selectedDays();
    const count = days.length;
    let summary = 'No dates selected';
    if (count) summary = isContiguous(days)
      ? `${rangeLabel(days[0], days.at(-1))} · ${count} ${count === 1 ? 'day' : 'days'} selected`
      : `${count} individual dates selected`;
    $('rqSelectionSummary').textContent = summary;
    $('rqSelectedDates').value = JSON.stringify(days);
    $('rqClear').hidden = !count && !state.inputError;
    const closedDay = days.find(isClosed);
    const error = state.inputError || (closedDay ? `Requests for ${monthFormat.format(fromDate(closedDay))} are closed. Change the selected dates.` : '');
    $('rqRequestError').textContent = error;
    $('rqRequestError').hidden = !error;
    $('rqSubmit').disabled = !initial.surgeonId || !count || Boolean(error || state.savingAction || state.conflict);
    $('rqSubmit').textContent = state.savingAction === 'add' ? 'Submitting…' : 'Submit request';

    const autoDays = [...draftAutomatic].sort();
    $('rqAutoPreview').hidden = !autoDays.length;
    const autoText = autoDays.slice(0, 5).map(dayLabel).join(', ');
    $('rqAutoDates').textContent = autoText + (autoDays.length > 5 ? ` and ${autoDays.length - 5} more dates` : '');

    const group = state.availability?.cohorts?.find(item => item.key === state.cohort);
    const member = group?.members?.some(person => person.id === initial.surgeonId);
    const affected = [...new Set([...days, ...autoDays])].sort();
    const visible = affected.filter(day => Boolean(cohortDay(day)));
    const impacts = member ? visible.slice(0, 5) : [];
    $('rqImpact').hidden = !impacts.length;
    $('rqImpactHeading').textContent = `${state.cohort.toUpperCase()} availability after request`;
    $('rqImpactList').replaceChildren(...impacts.map(day => {
      const availability = cohortDay(day);
      const countBefore = availability.available_count;
      const countAfter = availability.available_ids.includes(initial.surgeonId) ? countBefore - 1 : countBefore;
      const row = document.createElement('li');
      const date = document.createElement('span');
      date.textContent = dayLabel(day);
      const change = document.createElement('strong');
      change.textContent = countAfter === countBefore ? `${countAfter} available` : `${countBefore} → ${countAfter} available`;
      row.append(date, change);
      return row;
    }));
    $('rqImpactMore').hidden = !impacts.length || affected.length <= impacts.length;
    $('rqImpactMore').textContent = visible.length > impacts.length
      ? `Showing ${impacts.length} of ${visible.length} dates in view.`
      : 'Open the other selected months to see their availability.';
  }

  function refresh() {
    const derived = automaticDraft();
    decorateCalendar(derived);
    renderReview(derived);
  }

  function replaceDates(days) {
    state.inputError = '';
    state.dates = new Set(days);
    state.addBase = state.dates.size ? (state.addBase || state.versions) : null;
    setDateInputs();
    refresh();
  }

  function updateSavedList() {
    const first = `${state.month}-01`;
    const end = `${moveMonth(state.month, 1)}-01`;
    const ranges = saved.filter(range => range.end >= first && range.start < end);
    // Include a month-end no-call in both months so it can be removed beside its leave.
    for (const entry of automaticEntries) {
      if (entry.source_date < first || entry.date >= end) continue;
      if (savedOn(entry.date).some(range => range.kind !== 'no_call')) continue;
      ranges.push({kind: 'automatic', start: entry.date, end: entry.date,
                   sourceType: entry.source_type, sourceDate: entry.source_date});
    }
    ranges.sort((a, b) => a.start.localeCompare(b.start) || a.kind.localeCompare(b.kind));
    $('rqAutoHelp').hidden = !ranges.some(range => range.kind === 'automatic');
    $('rqSavedMonth').textContent = monthFormat.format(monthDate(state.month));
    $('rqDeleteForm').hidden = !ranges.length;
    $('rqSavedEmpty').hidden = !!ranges.length;
    $('rqRemove').disabled = true;
    $('rqSavedList').replaceChildren(...ranges.map(range => {
      const item = document.createElement('li');
      const label = document.createElement('label');
      const checkbox = document.createElement('input');
      checkbox.type = 'checkbox';
      checkbox.value = JSON.stringify({reqType: range.kind, start: range.start, end: range.end,
                                       sourceType: range.sourceType});
      const date = document.createElement('span');
      date.textContent = rangeLabel(range.start, range.end);
      const kind = document.createElement('span');
      const auto = range.kind === 'automatic';
      kind.className = `rq-saved-kind rq-${auto ? 'no_call rq-automatic' : range.kind}`;
      kind.textContent = auto ? 'Auto no call' : labels[range.kind];
      label.append(checkbox, date, kind);
      if (auto) {
        const note = document.createElement('span');
        note.className = 'rq-note';
        const leave = range.sourceType === 'study_leave' ? 'study leave' : 'unavailability';
        note.textContent = `Before ${leave} on ${dayLabel(range.sourceDate)}`;
        label.append(note);
      }
      item.append(label);
      return item;
    }));
  }

  function syncRemoveButton() {
    const checked = $('rqSavedList').querySelector(':checked');
    state.removeBase = checked ? (state.removeBase || state.versions) : null;
    $('rqRemove').disabled = !checked || Boolean(state.savingAction || state.conflict);
    $('rqRemove').textContent = state.savingAction === 'remove' ? 'Removing…' : 'Remove selected';
  }

  function syncView() {
    const [year, month] = state.month.split('-').map(Number);
    for (const id of ['rqRequestForm', 'rqDeleteForm', 'rqSurgeonForm', 'rqExportForm']) {
      const form = $(id);
      if (!form) continue;
      form.elements.year.value = year;
      form.elements.month.value = month;
      if (form.elements.cohort) form.elements.cohort.value = state.cohort;
    }
    const url = new URL(window.location.href);
    url.searchParams.set('year', year);
    url.searchParams.set('month', month);
    url.searchParams.set('cohort', state.cohort);
    if (page.dataset.panel === 'saved') url.searchParams.set('panel', 'saved');
    else url.searchParams.delete('panel');
    window.history.replaceState(null, '', url);
  }

  function scheduleRefresh() {
    clearTimeout(state.refreshTimer);
    if (!document.hidden) {
      state.refreshTimer = setTimeout(loadAvailability, 60000 + Math.random() * 5000);
    }
  }

  async function loadAvailability() {
    if (document.hidden || state.loading || state.savingAction) return;
    clearTimeout(state.refreshTimer);
    const controller = new AbortController();
    state.loading = controller;
    $('rqRetry').hidden = true;
    if (!state.availability) $('rqAvailabilityStatus').textContent = 'Loading availability…';
    const first = `${state.month}-01`;
    const url = new URL(page.dataset.calendarUrl, window.location.origin);
    url.searchParams.set('start', first === '0001-01-01' ? first : relativeDay(first, -1));
    url.searchParams.set('end', `${moveMonth(state.month, 1)}-01`);
    if (initial.surgeonId) url.searchParams.set('surgeon_id', initial.surgeonId);
    try {
      const response = await fetch(url, {
        signal: controller.signal, cache: 'no-store',
        headers: state.etag ? {'If-None-Match': state.etag} : {},
      });
      if (!response.ok && response.status !== 304) throw new Error('Availability request failed');
      const result = response.status === 304 ? null : await response.json();
      if (state.loading !== controller) return;
      if (result) {
        state.availability = result;
        state.etag = response.headers.get('ETag');
        if (result.selected && JSON.stringify(result.selected.versions) !== JSON.stringify(state.versions)) {
          setPersonalRequests(result.selected);
          // Keep the exact ranges the user checked until the edit is finished.
          if (!state.removeBase) updateSavedList();
        }
        refresh();
        if ($('rqDayDialog').open) showDay($('rqDayDialog').dataset.day);
      }
      $('rqAvailabilityStatus').textContent = '';
      if (state.conflict) $('rqReviewEdits').hidden = false;
    } catch (error) {
      if (controller.signal.aborted || state.loading !== controller) return;
      $('rqAvailabilityStatus').textContent = state.availability
        ? 'Refresh failed. Showing the last available calendar.' : 'Could not load availability.';
      $('rqRetry').hidden = false;
    } finally {
      if (state.loading === controller) {
        state.loading = null;
        scheduleRefresh();
      }
    }
  }

  function showMonth(value) {
    if (!/^\d{4}-(0[1-9]|1[0-2])$/.test(value) || value < '0001-01' || value > '9999-11') {
      $('rqMonth').value = state.month;
      return;
    }
    state.month = value;
    state.loading?.abort();
    state.loading = null;
    state.etag = null;
    state.availability = null;
    state.removeBase = null;
    $('rqMonth').value = value;
    $('rqPrev').disabled = value === '0001-01';
    $('rqNext').disabled = value === '9999-11';
    syncView();
    buildCalendar();
    updateSavedList();
    refresh();
    loadAvailability();
  }

  function datesFromInputs(event) {
    let start = $('rqFrom').value;
    let end = $('rqThrough').value;
    if (!start && event.target.id === 'rqFrom') {
      replaceDates([]);
      return;
    }
    if (!start) start = end;
    if (!end || (event.target.id === 'rqFrom' && end < start)) end = start;
    const days = start && end ? dateRange(start, end) : [];
    if (!days) {
      state.dates.clear();
      state.addBase = null;
      state.inputError = end < start ? 'Through must be on or after From.' : 'Choose a shorter date range.';
      refresh();
      return;
    }
    state.rangeAnchor = start || null;
    replaceDates(days);
    if (start && start.slice(0, 7) !== state.month) showMonth(start.slice(0, 7));
  }

  function showDay(day) {
    const group = cohortDay(day);
    if (!group) return;
    $('rqDayTitle').textContent = fullDayFormat.format(fromDate(day));
    $('rqDayGroup').textContent = $('rqCohort').selectedOptions[0].textContent;
    $('rqAvailableTitle').textContent = `Available (${group.available_count})`;
    $('rqRequestedTitle').textContent = `Have requests (${group.unavailable_count})`;
    for (const [id, names] of [['rqAvailableNames', group.available_names], ['rqRequestedNames', group.unavailable_names]]) {
      $(id).replaceChildren(...(names.length ? names : ['None']).map(name => {
        const li = document.createElement('li');
        li.textContent = name;
        return li;
      }));
    }
    const ownNotes = savedOn(day).map(range => labels[range.kind]);
    for (const entry of automatic.get(day) || []) {
      ownNotes.push(`Automatic no call before ${labels[entry.source_type].toLowerCase()} on ${dayLabel(entry.source_date)}`);
    }
    if (state.dates.has(day)) ownNotes.push(`Draft ${labels[state.type].toLowerCase()}`);
    if (automaticDraft().has(day)) ownNotes.push('Draft automatic no call');
    $('rqDayRequests').hidden = !ownNotes.length;
    $('rqDayRequests').textContent = ownNotes.join(' · ');
    $('rqDayDialog').dataset.day = day;
    if (!$('rqDayDialog').open) $('rqDayDialog').showModal();
  }

  function switchPanel(savedPanel) {
    page.dataset.panel = savedPanel ? 'saved' : 'new';
    $('rqNewTab').setAttribute('aria-pressed', String(!savedPanel));
    $('rqSavedTab').setAttribute('aria-pressed', String(savedPanel));
    syncView();
  }

  $('rqSurgeonForm').addEventListener('submit', event => {
    if (event.submitter?.value === String(initial.surgeonId ?? '')) {
      event.preventDefault();
      const picker = $('rqSurgeonPicker');
      picker.open = false;
      picker.querySelector('summary').focus();
    } else if (state.dates.size && !window.confirm('Discard these dates and change the surgeon selection?')) {
      event.preventDefault();
    }
  });
  $('rqPrev').addEventListener('click', () => showMonth(moveMonth(state.month, -1)));
  $('rqNext').addEventListener('click', () => showMonth(moveMonth(state.month, 1)));
  $('rqMonth').addEventListener('change', event => showMonth(event.target.value));
  $('rqCohort').addEventListener('change', event => {
    state.cohort = event.target.value;
    syncView();
    refresh();
  });
  $('rqRetry').addEventListener('click', loadAvailability);
  $('rqNewTab').addEventListener('click', () => switchPanel(false));
  $('rqSavedTab').addEventListener('click', () => switchPanel(true));
  $('rqClear').addEventListener('click', () => {
    state.rangeAnchor = null;
    replaceDates([]);
  });
  $('rqFrom').addEventListener('change', datesFromInputs);
  $('rqThrough').addEventListener('change', datesFromInputs);
  $('rqRequestForm').addEventListener('change', event => {
    if (event.target.name !== 'request_type') return;
    state.type = event.target.value;
    refresh();
  });
  $('rqMonthGrid').addEventListener('click', event => {
    const check = event.target.closest('[data-check-date]');
    if (check && !check.disabled) {
      showDay(check.dataset.checkDate);
      return;
    }
    const select = event.target.closest('[data-select-date]');
    if (!select || select.disabled) return;
    if (page.dataset.panel === 'saved' && window.matchMedia('(max-width: 900px)').matches) switchPanel(false);
    const date = select.dataset.selectDate;
    const days = new Set(state.dates);
    if (event.shiftKey && state.rangeAnchor) {
      const [from, through] = [state.rangeAnchor, date].sort();
      for (const day of dateRange(from, through) || []) days.add(day);
    } else if (days.has(date)) days.delete(date);
    else days.add(date);
    state.rangeAnchor = date;
    replaceDates(days);
  });
  async function saveEdit(form, action, expected) {
    if (state.savingAction || state.conflict) return;
    state.loading?.abort();
    state.loading = null;
    state.savingAction = action;
    $('rqEditNotice').hidden = true;
    refresh();
    syncRemoveButton();
    const data = new FormData(form);
    data.set('expected_versions', JSON.stringify(expected));
    let navigating = false;
    try {
      const response = await fetch(form.action, {method: 'POST', body: data, headers: {Accept: 'application/json'}});
      if (!response.headers.get('Content-Type')?.includes('application/json')) {
        throw new Error('The server could not confirm this edit. Refresh the calendar before retrying.');
      }
      const result = await response.json();
      if (response.status === 409) {
        state.conflict = action;
        $('rqReviewEdits').hidden = true;
        throw new Error(result.error + (action === 'remove'
          ? ' Review the updated calendar and select the requests to remove again.'
          : ' Your selected dates are kept. Review the updated calendar before submitting again.'));
      }
      if (!response.ok || !result.location) throw new Error(result.error || 'Could not confirm this edit.');
      window.location.assign(result.location);
      navigating = true;
    } catch (error) {
      $('rqEditMessage').textContent = error instanceof TypeError
        ? 'Connection interrupted. Check the refreshed calendar before retrying.' : error.message;
      $('rqEditNotice').hidden = false;
      $('rqEditNotice').focus();
    } finally {
      if (!navigating) {
        state.savingAction = null;
        refresh();
        syncRemoveButton();
        loadAvailability();
      }
    }
  }
  $('rqReviewEdits').addEventListener('click', () => {
    if (state.conflict === 'remove') {
      state.removeBase = null;
      updateSavedList();
    } else if (state.conflict === 'add') {
      state.addBase = state.dates.size ? state.versions : null;
    }
    state.conflict = null;
    $('rqEditNotice').hidden = true;
    $('rqReviewEdits').hidden = true;
    syncRemoveButton();
    refresh();
  });
  $('rqRequestForm').addEventListener('submit', event => {
    event.preventDefault();
    if (!$('rqSubmit').disabled) saveEdit(event.target, 'add', state.addBase);
  });
  $('rqDeleteForm').addEventListener('change', () => {
    syncRemoveButton();
    if (!state.removeBase) updateSavedList();
  });
  $('rqDeleteForm').addEventListener('submit', event => {
    event.preventDefault();
    const ranges = [...$('rqSavedList').querySelectorAll(':checked')].map(input => JSON.parse(input.value));
    if (!ranges.length || !window.confirm(`Remove ${ranges.length} selected ${ranges.length === 1 ? 'request' : 'requests'}?`)) {
      return;
    }
    $('rqDeleteRequests').value = JSON.stringify(ranges);
    saveEdit(event.target, 'remove', state.removeBase);
  });
  document.addEventListener('visibilitychange', () => {
    if (document.hidden) clearTimeout(state.refreshTimer);
    else loadAvailability();
  });
  window.addEventListener('focus', loadAvailability);
  window.addEventListener('pageshow', event => {
    if (!event.persisted) return;
    state.savingAction = null;
    syncRemoveButton();
    refresh();
    loadAvailability();
  });
  showMonth(state.month);
})();
