import { expect, test } from '@playwright/test';
import type { Consultation } from '../src/api/types';
import { act, jobRequest, OfflineEnv, readback, refreshEnvironments } from './support';

test('publishes model-specific effort menus and submits the chosen advisor effort', async ({ page }) => {
  const env = await OfflineEnv.start('accept');
  try {
    await page.goto(`${env.url}/new`);
    await refreshEnvironments(page);
    const model = page.getByLabel('第一位顾问：模型', { exact: true });
    const effort = page.getByLabel('第一位顾问：档位', { exact: true });
    const codex = ['low', 'medium', 'high', 'xhigh', 'max', 'ultra'];
    const claude = ['low', 'medium', 'high', 'xhigh', 'max'];
    await model.selectOption('gpt-6.2-astra');
    await expect(effort.locator('option')).toHaveText(codex);
    await effort.selectOption('ultra');
    await model.selectOption('claude-fable-5-2');
    await expect(effort.locator('option')).toHaveText(claude);
    await expect(effort).toHaveValue('high');
    await model.selectOption('gpt-6.2-astra');
    await effort.selectOption('ultra');
    await page.getByLabel('原始目标').fill('Check the six reasoning levels in the local workbench.');
    const submission = jobRequest(page, 'project.consult');
    await act(page, '请顾问完善');
    const advisor = { provider: 'codex', model: 'gpt-6.2-astra', effort: 'ultra' };
    expect((await submission).postDataJSON().args.advisors).toEqual([advisor]);
    await expect(page).toHaveURL(/\/consultations\//);
    const id = new URL(page.url()).pathname.split('/').at(-1)!;
    const consultation = await readback<Consultation>(page, `${env.url}/api/resources/consultation/${id}`);
    expect(consultation.status).toBe('succeeded');
    expect(consultation.seats[0]?.request).toEqual(advisor);

    await page.goto(`${env.url}/task-plans/new`);
    await page.getByLabel('指定复核模型', { exact: true }).check();
    const review = page.getByLabel('规划复核：模型', { exact: true });
    for (const name of ['gpt-6.2-sol', 'gpt-6.1-terra']) {
      await review.selectOption(name);
      await expect(page.getByLabel('规划复核：档位').locator('option')).toHaveText(codex);
    }
    await page.getByLabel('指定草拟模型', { exact: true }).check();
    await page.getByLabel('草拟模型：模型', { exact: true }).selectOption('claude-sonnet-5-5');
    const sonnet = page.getByLabel('草拟模型：档位', { exact: true });
    await expect(sonnet.locator('option')).toHaveText(claude);
  } finally {
    await env.stop();
  }
});
