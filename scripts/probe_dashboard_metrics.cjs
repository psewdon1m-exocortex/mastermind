const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const {chromium} = require('./lib/browser.cjs');

const web = path.resolve(__dirname, '../src/mastermind/web');
const origin = 'http://mastermind-metrics.invalid';
const instant = new Date('2026-12-16T00:00:00Z');
const sample = {
  sampled_at: instant.getTime()/1000,
  uptime_seconds: 123,
  cpu: {percent:null, cores:8},
  ram: {percent:20, used:2048, total:10240},
  disk: {percent:30, used:3072, total:10240},
};
const pageBody = [
  '<main id="root"></main><div id="notices"></div>',
  '<script type="module">',
  "import {state} from '/ui.js'; import {dashboard} from '/views.js';",
  "state.prefs={orders:{dashboard:[]}}; await dashboard(document.querySelector('#root'));",
  '</script>',
].join('');

(async()=>{
  const browser = await chromium.launch({headless:true});
  try {
    const page = await browser.newPage({serviceWorkers:'block', timezoneId:'UTC'});
    await page.clock.install({time:instant});
    let responses = 0;
    await page.route('**/*', async route => {
      const url = new URL(route.request().url());
      if (url.origin !== origin) return route.abort();
      if (url.pathname === '/') return route.fulfill({contentType:'text/html', body:pageBody});
      if (url.pathname === '/api/owner/metrics') {
        responses++;
        if (responses === 1) return route.fulfill({json:sample});
        if (responses === 2) return route.fulfill({json:{...sample, sampled_at:sample.sampled_at+3, cpu:{percent:0,cores:8}}});
        if (responses === 3) {
          return route.fulfill({status:503, json:{error:{message:'Synthetic temporarily unavailable response'}}});
        }
        return route.fulfill({json:{...sample, sampled_at:sample.sampled_at+9, cpu:{percent:14,cores:8}}});
      }
      if (url.pathname === '/api/owner/analytics') {
        return route.fulfill({json:{first:'2026-12-01', last:'2026-12-15', timezone:'UTC', days:[],
          connectedness:0, items:{total:0,notes:0,attachments:0}}});
      }
      if (/^\/[a-z_-]+\.js$/.test(url.pathname)) {
        return route.fulfill({contentType:'application/javascript', body:fs.readFileSync(path.join(web, url.pathname.slice(1)))});
      }
      return route.fulfill({status:404, body:''});
    });
    await page.goto(origin);
    const cpu = page.locator('[data-card="cpu"]');
    const scope = cpu.locator('[data-scope]');
    const progress = cpu.getByRole('progressbar');
    await cpu.getByText('Unknown · cores: 8',{exact:true}).waitFor();
    assert.equal(await progress.getAttribute('aria-valuenow'), null);

    await page.clock.runFor(3100);
    await cpu.getByText('0.0% · cores: 8',{exact:true}).waitFor();
    assert.equal(await progress.getAttribute('aria-valuenow'), '0');
    const measured = await scope.textContent();
    assert.match(measured, /Measured .+/);

    await page.clock.runFor(3100);
    await cpu.getByText('Stale',{exact:true}).waitFor();
    assert.equal(await scope.textContent(), measured.replace('Measured', 'Last measured'));
    assert.equal(await progress.getAttribute('aria-valuenow'), null);

    await page.clock.runFor(3100);
    await cpu.getByText('14.0% · cores: 8',{exact:true}).waitFor();
    assert.equal(await progress.getAttribute('aria-valuenow'), '14');
    assert.notEqual(await scope.textContent(), measured);

    for (let repeat = 0; repeat < 4; repeat++) {
      const response = page.waitForResponse(item => item.url() === origin + '/api/owner/metrics');
      await page.clock.runFor(3300);
      await response;
    }
    await cpu.getByText('Stale',{exact:true}).waitFor();
    assert.match(await scope.textContent(), /Last measured .+/);
    assert.equal(await progress.getAttribute('aria-valuenow'), null);
    console.log('PASS dashboard distinguishes an unknown, measured zero, failed refresh and expired sample in Chromium');
  } finally {
    await browser.close();
  }
})().catch(error=>{console.error(error);process.exitCode=1;});