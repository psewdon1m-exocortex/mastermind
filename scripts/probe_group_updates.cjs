const assert = require('node:assert/strict');
const path = require('node:path');
const { chromium } = require('./lib/browser.cjs');

const origin = 'https://mastermind-update.test';
const updatePath = '/api/owner/updates';
const requestId = 'a'.repeat(32);
const jobId = 'owned-fixture-update';
const active = {
  phase: 'APPLY_REQUESTED', job_state: 'PULLING', request_id: requestId, job_id: jobId,
  version: '0.1.1', progress: { mode: 'determinate', completed: 20, total: 100 },
};

async function exercise(browser, loseAcknowledgement) {
  const page = await browser.newPage();
  page.setDefaultTimeout(12000);
  let status = { state: 'idle' };
  let failures = 0;
  let submissions = 0;
  let offline = false;
  const errors = [];
  page.on('pageerror', error => errors.push(error.message));
  try {
    await page.route(origin + '/**', async route => {
      const request = route.request();
      const name = new URL(request.url()).pathname;
      if (name === '/') {
        return route.fulfill({ contentType: 'text/html', body: `
          <!doctype html><title>Mastermind updates</title>
          <script type="module">
            import {openGroupUpdates} from '/group-updates.js';
            openGroupUpdates();
          </script>` });
      }
      if (['/group-updates.js', '/ui.js', '/crusher.js'].includes(name)) {
        return route.fulfill({ contentType: 'text/javascript', path: path.join(__dirname, '../src/mastermind/web', name.slice(1)) });
      }
      if (name === updatePath + '/check') {
        const completed = status.phase === 'COMPLETED';
        return route.fulfill({ json: {
          installed_version: completed ? '0.1.1' : '0.1.0',
          available_version: '0.1.1', update_available: !completed, compatible: true,
        } });
      }
      if (name === updatePath && request.method() === 'POST') {
        submissions++;
        assert.deepEqual(request.postDataJSON(), { version: '0.1.1' });
        status = active;
        if (loseAcknowledgement) {
          offline = true;
          return route.fulfill({ status: 502, body: 'Gateway unavailable' });
        }
        return route.fulfill({ status: 201, json: status });
      }
      if (name === updatePath) {
        if (offline) {
          failures++;
          return route.fulfill({ status: 502, body: 'Gateway unavailable' });
        }
        return route.fulfill({ json: status });
      }
      return route.fulfill({ status: 404 });
    });
    await page.goto(origin);
    const install = page.getByRole('button', { name: 'Install 0.1.1', exact: true });
    await install.click();
    await page.getByRole('button', { name: 'Create backup and install' }).click();
    if (!loseAcknowledgement) {
      await page.getByText(jobId, { exact: true }).waitFor();
      assert.equal(await page.getByRole('progressbar').getAttribute('value'), '0.2');
      offline = true;
      await page.getByText('Last known installed', { exact: true }).waitFor();
      await page.getByText('Last known state', { exact: true }).waitFor();
      await page.getByText('Current progress is unavailable.', { exact: true }).waitFor();
    }
    await page.getByRole('status').filter({ hasText: 'Reconnecting to the existing job' }).waitFor();
    assert.equal(await install.isDisabled(), true);
    assert.equal(await page.getByRole('progressbar').count(), 0);
    while (failures < 2) {
      await page.waitForResponse(response => response.url() === origin + updatePath && response.status() === 502);
    }

    status = { ...active, phase: 'COMPLETED', job_state: 'COMPLETED' };
    offline = false;
    await page.getByText('COMPLETED', { exact: true }).waitFor();
    await page.getByText(jobId, { exact: true }).waitFor();
    await page.waitForFunction(() => [...document.querySelectorAll('dt')].some(
      label => label.textContent === 'Installed' && label.nextElementSibling.textContent === '0.1.1'
    ));
    assert.equal(await page.getByText('Last known state', { exact: true }).count(), 0);
    assert.equal(submissions, 1);
    assert.deepEqual(errors, []);
  } finally {
    await page.close();
  }
}

(async () => {
  const browser = await chromium.launch({ headless: true });
  try {
    await exercise(browser, false);
    await exercise(browser, true);
    console.log('PASS Chromium marked stale update status and resumed the same job without replay after HTTP 502.');
  } finally {
    await browser.close();
  }
})().catch(error => {
  console.error(error);
  process.exitCode = 1;
});
