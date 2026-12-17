import { expect, test } from '@playwright/test';
import type { Consultation, Workspace } from '../src/api/types';
import { act, ASTRA, expectRole, jobRequest, OfflineEnv, readback, refreshEnvironments } from './support';

test('pins every role and both sequential advisors to Astra Ultra without model controls', async ({ page }) => {
  const env = await OfflineEnv.start('accept');
  try {
    await page.goto(`${env.url}/new`);
    await refreshEnvironments(page);
    const response = await page.request.get(`${env.url}/api/workspace`);
    const ws = await response.json() as Workspace;
    expect(ws.presets.roles.length).toBeGreaterThan(0);
    for (const role of ws.presets.roles) {
      expect(role.candidates, role.id).toMatchObject([{ provider: 'codex', model: ASTRA.model, efforts: ['ultra'] }]);
    }
    await expect(page.getByRole('button', { name: '检查 Claude 环境' })).toHaveCount(0);
    await page.getByRole('radio', { name: '两位', exact: true }).click();
    await expectRole(page, '第一位顾问');
    await expectRole(page, '第二位顾问');
    await page.getByLabel('原始目标').fill('Check both advisor sessions.');
    const submission = jobRequest(page, 'project.consult');
    await act(page, '请顾问完善');
    expect((await submission).postDataJSON().args.advisors).toEqual([ASTRA, ASTRA]);
    await expect(page).toHaveURL(/\/consultations\//);
    const id = new URL(page.url()).pathname.split('/').at(-1)!;
    const consultation = await readback<Consultation>(page, `${env.url}/api/resources/consultation/${id}`);
    expect(consultation.status).toBe('succeeded');
    expect(consultation.seats.map((seat) => seat.request)).toEqual([ASTRA, ASTRA]);

    await page.goto(`${env.url}/task-plans/new`);
    await expectRole(page, '草拟模型');
    await expectRole(page, '规划复核');
  } finally {
    await env.stop();
  }
});
