// The shared walk from a goal to a claimed delegate stage, used by every scenario.
import { expect, type Page } from '@playwright/test';
import { act, expectRole, refreshEnvironments } from './support';

export const GOAL = 'Build the amount and summary, then outline monthly reporting.\n';
export const EDITED = `${GOAL}Use the checked output format.\n`;

export async function goalToPlan(page: Page, base: string, onConsultation?: (page: Page) => Promise<void>): Promise<void> {
  await page.goto(`${base}/new`);
  await refreshEnvironments(page);
  await page.getByLabel('原始目标').fill(GOAL);
  await expectRole(page, '第一位顾问');
  await act(page, '请顾问完善');
  await expect(page).toHaveURL(/\/consultations\//);
  if (onConsultation) await onConsultation(page);
  await page.getByLabel('确认的目标').fill(EDITED);
  await act(page, '按改过的确认');
  await expect(page).toHaveURL(/\/projects\//);
  await expectRole(page, '规划者');
  await act(page, '生成计划');
  await expect(page).toHaveURL(/\/plans\//);
}

export async function claim(page: Page, stageId: string, mode: 'direct' | 'delegate'): Promise<void> {
  const row = page.locator('.stage-list > li').filter({ has: page.locator('code', { hasText: new RegExp(`^${stageId}$`) }) });
  await expect(row).toBeVisible();
  if (mode === 'delegate') await row.getByRole('radio', { name: /分派/ }).click();
  await expectRole(row, '阶段负责人');
  await expectRole(row, '卡片复核');
  await act(page, '领取这个阶段', row);
  await expect(page).toHaveURL(/\/stages\//);
}

/** Direct stage: test with build and test, then a single review. */
export async function directStage(page: Page): Promise<void> {
  await act(page, '运行测试');
  await page.getByRole('radio', { name: '单席' }).first().click();
  await expectRole(page, '审核席位 1');
  await act(page, '开始审核');
  await expect(page.getByText('审核通过', { exact: true }).first()).toBeVisible();
}

/** Delegate stage: claim each leaf (review first), implement, then merge. */
export async function leavesToIntegration(page: Page, opts: { cancelFirst?: (page: Page) => Promise<void> } = {}): Promise<void> {
  for (let round = 0; round < 12; round++) {
    const claimable = page.locator('.leaf').filter({ has: page.getByRole('button', { name: '领取子卡' }) });
    if (await claimable.count()) {
      const leaf = claimable.first();
      if (await leaf.getByRole('button', { name: '领取子卡' }).isEnabled()) {
        await expectRole(leaf, '执行者');
        await act(page, '领取子卡', leaf);
        continue;
      }
    }
    const runnable = page.locator('.leaf').filter({ has: page.getByRole('button', { name: '实施', exact: true }) });
    if (await runnable.count()) {
      if (opts.cancelFirst) { const f = opts.cancelFirst; opts.cancelFirst = undefined; await f(page); continue; }
      await act(page, '实施', runnable.first());
      continue;
    }
    break;
  }
  await act(page, '合并子卡');
  await expect(page).toHaveURL(/\/integrations\//);
}

export async function integrationReview(page: Page, seats: 1 | 2 = 1): Promise<void> {
  await act(page, '运行测试');
  await reviewCandidate(page, seats);
}

export async function reviewCandidate(page: Page, seats: 1 | 2): Promise<void> {
  if (seats === 1) await page.getByRole('radio', { name: '单席' }).first().click();
  await expectRole(page, '审核席位 1');
  if (seats === 2) await expectRole(page, '审核席位 2');
  const off = page.getByLabel(/自动返工/);
  if (await off.isChecked()) await off.uncheck();
  await act(page, '开始审核');
}
