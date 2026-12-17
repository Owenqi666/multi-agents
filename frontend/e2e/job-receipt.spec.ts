import { expect, test } from '@playwright/test';
import { NetworkLog, OfflineEnv } from './support';

test('a lost 202 followed by a reload reuses the original goal job', async ({ page }) => {
  const env = await OfflineEnv.start('accept');
  const net = new NetworkLog(page);
  const goal = 'Recover the same submission after a lost acknowledgement.';
  const keys: (string | undefined)[] = [];
  const ids: string[] = [];
  try {
    page.on('dialog', (dialog) => void dialog.accept());
    await page.route('**/api/jobs', async (route) => {
      if (route.request().method() !== 'POST') return route.continue();
      keys.push(route.request().headers()['idempotency-key']);
      const response = await route.fetch();
      expect(response.status()).toBe(202);
      ids.push((await response.json()).job_id);
      if (ids.length === 1) return route.abort('connectionreset');
      return route.fulfill({ response });
    });
    await page.goto(env.url + '/new');
    const field = page.getByLabel('原始目标');
    const button = page.getByRole('button', { name: '直接确认为目标' });
    await field.fill(goal);
    // Restore the exact original inputs even when the user did not use defaults.
    const baseline = page.getByLabel('基线提交', { exact: true });
    await baseline.fill('HEAD');
    await page.getByRole('radio', { name: '不请顾问' }).click();
    await expect(button).toBeEnabled();
    await button.evaluate((b: HTMLButtonElement) => { b.click(); b.click(); });
    const message = await page.getByRole('alert').innerText();
    expect(keys).toHaveLength(1);
    await expect.poll(async () => (await (await page.request.get(env.url + '/api/jobs/' + ids[0])).json()).state).toBe('finished');
    await page.reload();
    await expect(field).toHaveValue(goal);
    const restored = await page.locator('.draft-note').innerText();
    expect(await baseline.inputValue()).toBe('HEAD');
    await expect(page.getByRole('radio', { name: '不请顾问' })).toBeChecked();
    await expect(page.locator('.draft-note').getByRole('link', { name: '最近的作业' })).toHaveAttribute('href', '/jobs');
    expect(await page.evaluate(() => JSON.stringify(sessionStorage))).not.toContain(goal);
    await expect(button).toBeEnabled();
    await button.click();
    await expect(page).toHaveURL(/\/projects\//);
    const projects = async () => (await (await page.request.get(env.url + '/api/runs?kind=project')).json()).items;
    const afterRetry = await projects();
    await net.record('recovered-submission', { message, restored, ids, projects: afterRetry.length });
    expect(afterRetry).toHaveLength(1);
    expect(ids).toEqual([ids[0], ids[0]]);
    expect(keys[0]).toBeTruthy();
    expect(keys[1]).toBe(keys[0]);
    expect(message).toContain('未收到提交回执');
    expect(restored).toContain('提交状态尚未确认');
    expect(restored).not.toContain('没提交');

    // Once acknowledged, explicitly submitting identical text is a new intent.
    await page.goto(env.url + '/new');
    await expect(field).toHaveValue('');
    await field.fill(goal);
    await baseline.fill('HEAD');
    await expect(button).toBeEnabled();
    await button.click();
    await expect(page).toHaveURL(/\/projects\//);
    expect(keys[2]).toBeTruthy();
    expect(keys[2]).not.toBe(keys[0]);
    expect(ids[2]).not.toBe(ids[0]);
    expect(await projects()).toHaveLength(2);
  } finally {
    await env.stop();
  }
});
