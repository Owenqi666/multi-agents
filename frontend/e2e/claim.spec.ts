import { execFileSync } from 'node:child_process';
import { expect, test } from '@playwright/test';
import type { ProjectPlan, Resource, Stage, Workspace } from '../src/api/types';
import { claim, directStage, goalToPlan, integrationReview } from './flow';
import { act, ASTRA, NetworkLog, OfflineEnv, expectRole } from './support';

test('领取阶段：独立前置阶段经过测试和审核后，可指定真实合并基线', async ({ page }) => {
  const env = await OfflineEnv.start('claim');
  const net = new NetworkLog(page);
  try {
    await goalToPlan(page, env.url);
    await page.getByRole('button', { name: '修订计划', exact: true }).click();
    const editor = page.getByRole('textbox', { name: '计划文档' });
    const document = JSON.parse(await editor.inputValue()) as NonNullable<ProjectPlan['document']>;
    document.stages.find((s) => s.stage_id === 'summary')!.depends_on = [];
    document.stages.find((s) => s.stage_id === 'report')!.depends_on = ['amount', 'summary'];
    await editor.fill(JSON.stringify(document));
    const originalPlan = page.url();
    await act(page, '保存为新版本');
    await expect(page).not.toHaveURL(originalPlan);
    const planUrl = page.url();
    const report = page.locator('.stage-list > li').filter({ has: page.locator('code', { hasText: /^report$/ }) });
    const reportClaim = report.getByRole('button', { name: '领取这个阶段', exact: true });
    const gate = (deps: string) => report.getByText(`等待前置阶段通过测试和审核：${deps}。`);
    await expect(gate('amount、summary')).toBeVisible();
    await expect(reportClaim).toBeDisabled();

    const amountRow = page.locator('.stage-list > li').filter({ has: page.locator('code', { hasText: /^amount$/ }) });
    await amountRow.getByLabel('实施交接模板').selectOption('v2');
    await claim(page, 'amount', 'direct');
    const amountUrl = page.url();
    // A claimed stage with an implementation is still missing its required evidence.
    await page.goto(planUrl);
    await expect(gate('amount、summary')).toBeVisible();
    await expect(reportClaim).toBeDisabled();
    await page.goto(amountUrl);
    await directStage(page);

    await page.goto(planUrl);
    await expect(gate('summary')).toBeVisible();
    await expect(reportClaim).toBeDisabled();
    const summaryRow = page.locator('.stage-list > li').filter({ has: page.locator('code', { hasText: /^summary$/ }) });
    await summaryRow.getByRole('radio', { name: /分派：/ }).click();
    await expectRole(summaryRow, '阶段负责人');
    await expectRole(summaryRow, '卡片复核');
    await expect(summaryRow.getByRole('radio', { name: /^三层/ })).toHaveCount(0);
    const start = page.waitForRequest((r) => r.method() === 'POST' && new URL(r.url()).pathname === '/api/jobs');
    await act(page, '领取这个阶段', summaryRow);
    expect((await start).postDataJSON().args).toMatchObject({
      mode: 'delegate', topology: 'two-tier', splitter: ASTRA, card_review: ASTRA,
    });
    await expect(page).toHaveURL(/\/stages\//);
    await expect(page.getByText('两层分派', { exact: true })).toBeVisible();
    const lanes = page.locator('.stage-weave svg.track').first();
    await expect(lanes).toContainText('Astra');
    await expect(lanes).not.toContainText('Terra');
    const summaryUrl = page.url();
    const leafRows = page.locator('.leaf');
    await expect(leafRows).toHaveCount(2);
    for (const leaf of await leafRows.all()) {
      await expectRole(leaf, '执行者');
      await expectRole(leaf, '子卡复核');
      await act(page, '领取子卡', leaf);
    }
    await page.getByLabel('批量实施默认交接模板').selectOption('v1');
    await leafRows.nth(0).getByLabel('实施交接模板').selectOption('auto');
    await leafRows.nth(1).getByLabel('实施交接模板').selectOption('v2');
    await leafRows.nth(1).getByLabel('实施交接模板').selectOption('');
    const batch = page.waitForRequest((r) => r.method() === 'POST' && r.postDataJSON()?.action === 'task.run_batch');
    await act(page, '并行实施 2 张子卡');
    const batchArgs = (await batch).postDataJSON().args;
    expect(batchArgs.implementation_template).toBe('v1');
    expect(batchArgs.implementation_templates).toEqual({ [batchArgs.planning_run_ids[0]]: 'auto' });
    await expect(leafRows.nth(0)).toContainText('Astra 默认使用 v2 短交接');
    await expect(leafRows.nth(1)).toContainText('手动指定');
    await act(page, '合并子卡');
    await expect(page).toHaveURL(/\/integrations\//);
    await integrationReview(page);

    const readStage = async (url: string): Promise<Stage> => {
      const id = new URL(url).pathname.split('/').pop()!;
      const response = await page.request.get(`${env.url}/api/resources/stage/${id}`);
      expect(response.ok()).toBe(true);
      return ((await response.json()) as Resource<Stage>).data!;
    };
    const [a, b, workspace] = await Promise.all([
      readStage(amountUrl),
      readStage(summaryUrl),
      page.request.get(`${env.url}/api/workspace`).then((r) => r.json() as Promise<Workspace>),
    ]);
    expect(a.review_satisfied).toBe(true);
    expect(a.implementation_template).toBe('v2');
    if (a.mode === 'direct') expect(a.implementation?.attempts[0]?.request).toMatchObject({
      prompt_template_version: 'implementation-handoff-v2', template_selection: { request: 'v2', reason: 'explicit' },
    });
    expect(b.review_satisfied).toBe(true);
    expect(b.mode).toBe('delegate');
    if (b.mode === 'delegate') {
      expect(b.topology).toBe('two-tier');
      expect(b.planning.attempts.draft[0]?.request.request.model).toBe(ASTRA.model);
      expect(b.planning.attempts.draft[0]?.runtime?.reported_model).toBeNull();
      expect(b.leaves.map((leaf) => leaf.implementation?.attempts[0]?.request.prompt_template_version)).toEqual([
        'implementation-handoff-v2', 'implementation-managed-v1',
      ]);
      for (const [index, leaf] of b.leaves.entries()) {
        const attempt = leaf.implementation?.attempts[0];
        expect(leaf.planning?.draft_projection?.executor).toMatchObject(ASTRA);
        expect(attempt?.request.decision.choice).toEqual(ASTRA);
        expect(attempt?.request.template_selection).toMatchObject({
          source_kind: 'delegated', planner_model: ASTRA.model, request: index === 0 ? 'auto' : 'v1',
          reason: index === 0 ? 'auto_astra_v2' : 'explicit',
        });
        if (index === 1) expect(attempt?.runtime?.reported_model).toBeNull();
        expect(leaf.implementation?.attempts[0]?.events).toEqual(expect.arrayContaining([
          expect.objectContaining({ policy: expect.objectContaining({ timeout: 1200, grace: 2 }) }),
        ]));
      }
    }
    expect(a.candidate).toBeTruthy();
    expect(b.candidate).toBeTruthy();

    // Create the merge object in this test's disposable fixture repository, leaving its
    // checked-out branch and the service's target ref alone.
    const git = (...args: string[]): string => execFileSync('git', [
      '-C', workspace.repository, '-c', 'user.name=Offline Fixture', '-c', 'user.email=offline@example.invalid',
      '-c', 'commit.gpgsign=false', ...args,
    ], { encoding: 'utf8' }).trim();
    const amount = a.candidate!;
    const summary = b.candidate!;
    const common = git('merge-base', amount, summary);
    expect(common).toBe(a.execution_baseline);
    expect(common).not.toBe(amount);
    expect(common).not.toBe(summary);
    const tree = git('merge-tree', '--write-tree', amount, summary);
    const merge = git('commit-tree', tree, '-p', amount, '-p', summary, '-m', 'Merge independent offline stage candidates');

    await page.goto(planUrl);
    await expect(reportClaim).toBeEnabled();
    await report.getByRole('textbox', { name: '执行基线（可选）' }).fill(merge);
    const action = page.waitForRequest((r) => r.method() === 'POST' && new URL(r.url()).pathname === '/api/jobs');
    await claim(page, 'report', 'delegate');
    const { args } = (await action).postDataJSON() as { args: { baseline: string; stage_id: string } };
    expect(args).toMatchObject({ baseline: merge, stage_id: 'report' });
    const done = await readStage(page.url());
    expect(done.execution_baseline).toBe(merge);
    expect(done.dependencies).toEqual([
      expect.objectContaining({ stage_id: 'amount', candidate: amount }),
      expect.objectContaining({ stage_id: 'summary', candidate: summary }),
    ]);
    await net.ready();
    expect(net.lockViolations()).toEqual([]);
    await net.record('claim', {
      result: 'passed', original_baseline: common, amount, summary, merge, stage: done.stage_run_id,
      batch_request: batchArgs,
      batch_leaf_handoffs: b.mode === 'delegate' ? b.leaves.map((leaf) => ({
        card_id: leaf.card_id, planning_run_id: leaf.planning?.planning_run_id,
        request: leaf.implementation?.attempts[0]?.request,
      })) : [],
    });
  } catch (error) {
    await net.record('claim', { result: 'failed', error: String(error) });
    throw error;
  } finally {
    await env.stop();
  }
});
