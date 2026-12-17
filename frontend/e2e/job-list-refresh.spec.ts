import { expect, test } from '@playwright/test';
import { OfflineEnv } from './support';

test('after an initial outage, refreshing recent jobs follows another tab’s job once', async ({ page }) => {
  const env = await OfflineEnv.start('accept');
  const job = { job_id: 'another', action: 'project.plan', args: { goal_id: 'other' }, state: 'running', result: null, error: null, exit_code: null };
  let lists = 0;
  let polls = 0;
  try {
    await page.route('**/api/jobs', (route) => {
      if (++lists === 1) return route.abort('connectionreset');
      return route.fulfill({ json: { items: lists === 2 ? [] : [job] } });
    });
    await page.route('**/api/jobs/another', (route) => {
      polls++;
      return route.fulfill({ json: { ...job, state: 'finished', exit_code: 0 } });
    });
    await page.goto(env.url + '/jobs');
    await expect(page.getByText('还没有作业', { exact: true })).toBeVisible();
    const refresh = page.getByRole('button', { name: '刷新列表' });
    await refresh.click();
    await expect(page.locator('html')).toHaveAttribute('data-job', 'running');
    await refresh.click();
    await expect(page.locator('html')).toHaveAttribute('data-job', 'none');
    await expect(page.locator('.job-list')).not.toContainText('运行中');
    await refresh.click();
    await expect.poll(() => lists).toBe(5);
    await expect(page.locator('.job-list')).not.toContainText('运行中');
    expect(polls).toBe(1);
  } finally {
    await env.stop();
  }
});
