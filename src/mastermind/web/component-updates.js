import {api, confirmation, pending} from './ui.js';
import {openGroupUpdates} from './group-updates.js';

const names = {obsidian: 'Obsidian', weaver: 'Weaver', bridge: 'Bridge'};
const terminal = new Set(['COMPLETED', 'ROLLED_BACK', 'FAILED']);

export const componentPanel = '<ul class="component-versions"></ul>';

function element(tag, text) {
  const el = document.createElement(tag);
  if (text !== undefined) el.textContent = text;
  return el;
}

function status(row, servitorAvailable) {
  if (row.install_version) return 'Compatible update available';
  if (!row.installed_version) return 'Installed version unavailable';
  if (!row.latest_version) return 'Release check unavailable';
  if (!row.available_update) return 'Up to date';
  return servitorAvailable ? 'Waiting for a compatible release for this component' : 'Installation requires Servitor';
}

function componentCard(id, label, list) {
  const item = element('li');
  item.dataset.component = id;
  const installed = element('dd', 'Loading…');
  const latest = element('dd', '—');
  const versions = element('dl');
  versions.append(element('dt', 'Installed'), installed, element('dt', 'Latest release'), latest);
  const notice = element('p');
  notice.setAttribute('role', 'status');
  const actions = element('div');
  actions.className = 'component-actions';
  const check = element('button', 'Check version');
  check.type = 'button';
  check.setAttribute('aria-label', 'Check version for ' + label);
  const update = element('button');
  update.type = 'button';
  update.hidden = true;
  actions.append(check, update);
  item.append(element('h3', label), versions, notice, actions);
  list.append(item);

  let row, job, checking = false, servitorAvailable, error = '';

  function render() {
    const busy = Boolean(job?.phase && !terminal.has(job.phase));
    const updating = busy && job.component === id;
    const target = updating ? job.component_version : row?.install_version || row?.available_update;
    update.hidden = !target;
    update.disabled = checking || busy || !row?.install_version;
    if (target) {
      update.textContent = (updating ? 'Updating to ' : 'Update to ') + target;
      update.setAttribute('aria-label', (updating ? 'Updating ' : 'Update ') + label + ' to ' + target);
    }
    notice.textContent = updating ? 'Update in progress…' : checking ? 'Checking release…'
      : error || (row ? status(row, servitorAvailable) : '');
  }

  check.onclick = () => pending(check, async () => {
    checking = true;
    error = '';
    render();
    try {
      const result = await api('/api/owner/component-updates/' + id + '/check', {method: 'POST', body: {}});
      row = result.components[id];
      servitorAvailable = result.servitor_available;
      installed.textContent = row.installed_version || 'Unavailable';
      latest.textContent = row.latest_version || 'Unavailable';
    } catch (failure) {
      if (failure.name !== 'AbortError') {
        row = undefined;
        latest.textContent = 'Unavailable';
        error = failure.message;
      }
    } finally {
      checking = false;
      render();
    }
  });
  update.onclick = () => openGroupUpdates({component: {id, label, row}});

  return {
    inventory(value) {
      if (!row) installed.textContent = value?.installed_version || 'Unavailable';
    },
    observe(value) {
      const finished = job?.component === id && job.request_id === value.request_id
        && !terminal.has(job.phase) && terminal.has(value.phase);
      job = value;
      if (finished && !checking) check.click();
      render();
    },
  };
}

function schemeCard(list) {
  const item = element('li');
  item.dataset.component = 'scheme';
  const installed = element('dd', 'Loading…');
  const latestLabel = element('dt', 'Latest release');
  const latest = element('dd', '—');
  const previous = element('dd', '—');
  const data = element('dl');
  data.append(element('dt', 'Installed'), installed, latestLabel, latest,
    element('dt', 'Previous version'), previous);
  const notice = element('p');
  notice.setAttribute('role', 'status');
  const actions = element('div');
  actions.className = 'component-actions';
  const check = element('button', 'Check version');
  check.setAttribute('aria-label', 'Check version for Scheme');
  const update = element('button');
  const rollback = element('button');
  for (const button of [check, update, rollback]) button.type = 'button';
  actions.append(check, update, rollback);
  item.append(element('h3', 'Scheme'), data, notice, actions);
  list.append(item);

  let state, offer, busy = false, checked = false;

  function render() {
    installed.textContent = state?.active.version || (busy ? 'Loading…' : 'Unavailable');
    const lastCheck = state?.last_check;
    latestLabel.textContent = lastCheck && !checked ? 'Last verified release' : 'Latest release';
    latest.textContent = lastCheck?.version || '—';
    latest.title = lastCheck ? new Date(lastCheck.checked_at * 1000).toLocaleString() : '';
    previous.textContent = state?.previous?.version || '—';
    update.hidden = !offer;
    rollback.hidden = !state?.previous;
    check.disabled = update.disabled = rollback.disabled = busy;
    if (offer) update.textContent = 'Update to ' + offer.version;
    if (state?.previous) rollback.textContent = 'Return to ' + state.previous.version;
  }

  async function run(action) {
    busy = true;
    render();
    try {
      await action();
    } catch (error) {
      if (error.name !== 'AbortError') notice.textContent = error.message;
    } finally {
      busy = false;
      if (item.isConnected) render();
    }
  }

  check.onclick = () => {
    offer = undefined;
    checked = false;
    notice.textContent = 'Checking Forge releases…';
    return run(async () => {
      state = await api('/api/owner/scheme/check', {method: 'POST', body: {}});
      offer = state.update;
      checked = true;
      notice.textContent = offer ? 'Verified update available' : 'Up to date';
    });
  };

  function change(action, release) {
    const title = action === 'update' ? 'Update Scheme to ' : 'Return Scheme to ';
    confirmation(title + release.version, 'Open Scheme canvases again to load the selected editor version.', async () => {
      busy = true;
      render();
      try {
        state = await api('/api/owner/scheme/' + action, {method:'POST', body:{
          version:release.version, manifest_sha256:release.manifest_sha256,
        }});
        offer = undefined;
        notice.textContent = 'Scheme ' + state.active.version + ' is active. Reopen open canvases.';
      } finally {
        busy = false;
        if (item.isConnected) render();
      }
    }, action === 'update' ? 'Update Scheme' : 'Roll back Scheme');
  }

  update.onclick = () => change('update', offer);
  rollback.onclick = () => change('rollback', state.previous);
  void run(async () => { state = await api('/api/owner/scheme'); });
}

export function bindComponentUpdates(root) {
  const list = root.querySelector('[data-card="components"] .component-versions');
  const cards = Object.entries(names).map(([id, label]) => [id, componentCard(id, label, list)]);
  schemeCard(list);
  void api('/api/owner/component-updates').then(({components}) => {
    if (list.isConnected) cards.forEach(([id, card]) => card.inventory(components[id]));
  }).catch(() => {
    if (list.isConnected) cards.forEach(([, card]) => card.inventory());
  });
  return job => cards.forEach(([, card]) => card.observe(job));
}
