const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { chromium } = require('playwright-core');

const html = fs.readFileSync(path.join(__dirname, 'about.html'), 'utf8');
const slots = (total, success) => [{
  start_time: 2000000000, end_time: 2000001800,
  total_requests: total, success_count: success, error_count: total - success,
  success_rate: total ? success / total * 100 : 100, status: total === success ? 'green' : 'red',
}];
function status(model, total, success, extra = {}) {
  return { model_name: model, display_name: model, group: 'default', group_name: 'default',
    total_requests: total, success_count: success, error_count: total - success,
    success_rate: total ? success / total * 100 : 100, current_status: total === success ? 'green' : 'red',
    slot_data: slots(total, success), ...extra };
}
const model = 'gpt-example-a-very-long-model-name-for-mobile';
const fixtures = [
  status(model, 8, 6, { channels: [
    status(model, 3, 3, { channel_id: 11, channel_name: 'Alpha <channel>' }),
    status(model, 5, 3, { channel_id: 12, channel_name: 'Beta', recent_avg_first_response_time: 2400 }),
  ] }),
  status('other-model', 2, 2, { channels: [
    status('other-model', 2, 2, { channel_id: 11, channel_name: 'Alpha <channel>' }),
  ] }),
];

(async () => {
  const browser = await chromium.launch({ executablePath: process.env.CHROMIUM_PATH || 'chromium-browser',
    headless: true, args: ['--no-sandbox', '--disable-gpu'] });
  try {
    for (const width of [1440, 390]) {
      const page = await browser.newPage({ viewport: { width, height: 900 } });
      const errors = [];
      let fail = false;
      page.on('pageerror', e => errors.push(e.message));
      await page.route('http://model-status.test/**', async route => {
        const url = route.request().url();
        if (url.endsWith('/model-status')) {
          return route.fulfill({ contentType: 'text/html', body: '<!doctype html><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">' + html });
        }
        if (fail) return route.fulfill({ status: 503, contentType: 'application/json', body: JSON.stringify({ success: false, message: 'offline' }) });
        const data = url.endsWith('/config') ? { site_title: 'Model Status', refresh_interval: 1800 } : fixtures;
        await route.fulfill({ contentType: 'application/json', body: JSON.stringify({ success: true, data }) });
      });
      await page.goto('http://model-status.test/model-status');
      await page.locator('#ms-grid > .ms-card').nth(1).waitFor();
      assert.equal(await page.locator('#ms-channel option').count(), 3);
      assert.equal(await page.locator('#ms-stat-requests').textContent(), '10');
      const filterBox = await page.locator('#ms-channel').boundingBox();
      const refreshBox = await page.locator('#ms-refresh').boundingBox();
      assert(refreshBox.y >= filterBox.y + filterBox.height, 'refresh is below channel filter');
      await page.selectOption('#ms-channel', '12');
      assert.equal(await page.locator('#ms-grid > .ms-card').count(), 1);
      assert.equal(await page.locator('#ms-stat-requests').textContent(), '5');
      assert.equal(await page.locator('#ms-stat-rate').textContent(), '60.0%');
      await page.locator('button[data-view]').click();
      assert(await page.locator('#ms-details').evaluate(el => el.open));
      assert.equal(await page.locator('#ms-details-grid > .ms-card').count(), 2);
      assert.equal(await page.locator('#ms-details-grid .ms-model-name').first().textContent(), 'Alpha <channel>');
      assert.equal(await page.locator('#ms-details-grid channel').count(), 0, 'channel name is escaped');
      const button = await page.locator('#ms-details-close').boundingBox();
      assert(button.width === 36 && button.height === 36);
      assert(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), 'no page overflow');
      assert(await page.locator('#ms-details').evaluate(el => el.scrollWidth <= el.clientWidth), 'no dialog overflow');
      await page.screenshot({ path: path.join(process.env.TMPDIR || '/tmp', `model-status-channels-${width}.png`), fullPage: true });
      await page.keyboard.press('Escape');
      assert(!(await page.locator('#ms-details').evaluate(el => el.open)));
      await page.selectOption('#ms-channel', '11');
      await page.fill('#ms-search', 'other');
      assert.equal(await page.locator('#ms-grid > .ms-card').count(), 1);
      assert.equal(await page.locator('#ms-stat-requests').textContent(), '2');
      await page.locator('button[data-view]').click();
      await page.locator('#ms-details-close').click();
      assert(!(await page.locator('#ms-details').evaluate(el => el.open)));
      await page.fill('#ms-search', 'no matches');
      assert.equal(await page.locator('#ms-grid > .ms-card').count(), 0);
      assert.match(await page.locator('#ms-message').textContent(), /暂无/);
      await page.fill('#ms-search', '');
      await page.locator('#ms-refresh').click();
      await page.waitForFunction(() => !document.getElementById('ms-refresh').disabled);
      assert.equal(await page.locator('#ms-channel').inputValue(), '11', 'refresh preserves channel selection');
      fail = true;
      await page.locator('#ms-refresh').click();
      await page.locator('.ms-error').waitFor();
      fail = false;
      await page.locator('#ms-refresh').click();
      await page.locator('#ms-grid > .ms-card').nth(1).waitFor();
      assert.deepEqual(errors, []);
      await page.close();
      console.log(`PASS ${width}px: channel filter, counts, detail dialog, escaping, keyboard, refresh, recovery and layout`);
    }
  } finally {
    await browser.close();
  }
})().catch(error => { console.error(error); process.exitCode = 1; });
