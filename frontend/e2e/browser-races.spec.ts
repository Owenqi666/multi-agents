import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';
import { expect, test, type Page } from '@playwright/test';
import type { IntegrationRecord, Job, ProjectPlan, Resource, Stage, Workspace } from '../src/api/types';
import { ASTRA, isLockingRead, NetworkLog, OfflineEnv, expectRole, REPO, settled } from './support';

function acceptSample<T>(name: string): T {
  return JSON.parse(readFileSync(resolve(REPO, 'docs/web-api/samples/accept', `${name}.json`), 'utf8')) as T;
}

const held: Job = {
  job_id: 'held', action: 'project.plan', state: 'running', args: {}, exit_code: null, result: null, error: null,
};
const cancelled: Job = { ...held, state: 'finished', exit_code: 130, cancel_requested_at: '2026-01-01T00:00:00Z' };

test('整题工作流切换语言保留预算、顾问、反馈与独审记录', async ({ page }) => {
  const env = await OfflineEnv.start('accept');
  try {
    const workspace = acceptSample<Workspace>('006');
    for (const role of workspace.presets.roles) {
      role.candidates = [{ provider: 'codex', family: 'Astra', model: ASTRA.model, efforts: [ASTRA.effort] }];
    }
    const candidate = 'c'.repeat(40);
    const id = 'locale-goal';
    const owner = { goal_id: id, status: 'candidate_ready', implementation: ASTRA, candidate, attempts: [], review: null };
    const reads: string[] = [];
    await page.route('**/api/**', async (route) => {
      const path = new URL(route.request().url()).pathname;
      if (route.request().method() === 'POST') {
        return route.fulfill({ status: 202, json: { job_id: 'owner', state: 'queued' } });
      }
      reads.push(path);
      if (path === '/api/workspace') return route.fulfill({ json: workspace });
      if (path === '/api/jobs') return route.fulfill({ json: { items: [] } });
      if (path === '/api/jobs/owner') return route.fulfill({ json: { ...held, job_id: 'owner', action: 'project.owner.work' } });
      if (path === '/api/resources/goal/' + id) return route.fulfill({ json: {
        kind: 'goal', id, artifacts: [], data: { goal_id: id, project_id: 'p', confirmed_goal: 'Preserve the API', owner },
      } });
      return route.fulfill({ status: 404, json: { error: { code: 'not_found', message: path } } });
    });
    await page.goto(env.url + '/goals/' + id);
    await page.getByLabel('整题限时（分钟）').fill('5');
    await page.getByLabel('给负责人的补充说明').fill('Cover n = 0');
    await page.getByLabel('提交给审核者的实测记录（可选）').fill('Review material only');
    await page.getByLabel('负责人请求协助时调用顾问').check();
    const before = [...reads];
    await page.getByRole('radio', { name: 'English' }).click();
    await expect(page.getByRole('button', { name: 'Run whole-task workflow' })).toBeEnabled();
    expect(await page.getByLabel('Task time limit (minutes)').inputValue()).toBe('5');
    expect(await page.getByLabel('Additional feedback for the owner').inputValue()).toBe('Cover n = 0');
    expect(await page.getByLabel('Test evidence for the reviewer (optional)').inputValue()).toBe('Review material only');
    await expect(page.getByLabel('Consult an advisor when the owner requests help')).toBeChecked();
    expect(reads).toEqual(before);
    const sent = page.waitForRequest((r) => r.method() === 'POST' && new URL(r.url()).pathname === '/api/jobs');
    await page.getByRole('button', { name: 'Run whole-task workflow' }).click();
    expect((await sent).postDataJSON()).toEqual({
      action: 'project.owner.work', args: { goal_id: id, candidate, seat: ASTRA, advisor: ASTRA, timeout: 300, feedback: 'Cover n = 0' },
    });
  } finally {
    await env.stop();
  }
});

test('集成重读断网时保留资料但停用接受，重新读到同一集成才恢复', async ({ page }) => {
  const env = await OfflineEnv.start('accept');
  try {
    const record = acceptSample<Resource<IntegrationRecord>>('052');
    const it = record.data!;
    it.acceptance = null;
    it.current_eligible = true;
    it.reviews[0]!.current_eligible = true;
    let attempts = 0;
    let writes = 0;
    await page.route('**/api/**', async (route) => {
      const path = new URL(route.request().url()).pathname;
      if (route.request().method() !== 'GET') {
        writes++;
        return route.abort();
      }
      if (path === '/api/workspace') return route.fulfill({ json: acceptSample('006') });
      if (path === '/api/jobs') return route.fulfill({ json: { items: [] } });
      if (path === '/api/resources/integration/' + it.integration_id) {
        if (++attempts === 2) return route.abort('connectionrefused');
        return route.fulfill({ json: record });
      }
      return route.fulfill({ status: 404, json: { error: { code: 'not_found', message: path } } });
    });
    await page.goto(env.url + '/integrations/' + it.integration_id);
    const accept = page.getByRole('button', { name: '接受', exact: true });
    await expect(accept).toBeEnabled();
    await page.getByRole('link', { name: '作业', exact: true }).click();
    await expect(page.locator('h1')).toHaveText('最近的作业');
    await page.goBack();
    await expect(page.locator('main .stale-note')).toBeVisible();
    await settled(page);
    await expect(accept).toBeDisabled();
    await expect(page.locator('main')).toContainText('连不上本机服务');
    await expect(page.locator('main')).not.toContainText('作业运行中');
    await page.getByRole('radio', { name: 'English' }).click();
    await expect(page.locator('main')).not.toContainText('A job is running');
    expect(attempts).toBe(2);
    await page.locator('main .stale-note').getByRole('button', { name: 'Read again' }).click();
    await page.getByRole('radio', { name: '中文' }).click();
    await expect(accept).toBeEnabled();
    expect(attempts).toBe(3);
    expect(writes).toBe(0);
  } finally {
    await env.stop();
  }
});

async function settleFrames(page: Page): Promise<void> {
  // Let the response go through fetch, state publication and the next rendered effects.
  await page.evaluate(() => new Promise<void>((done) => requestAnimationFrame(() => requestAnimationFrame(() => done()))));
}

function requestGate() {
  let release: () => void;
  const promise = new Promise<void>((resolve) => { release = resolve; });
  return { promise, resolve: () => release() };
}

test('阶段窄屏中英文切换后仍完整显示仓外文件名和两份摘要', async ({ page }) => {
  const env = await OfflineEnv.start('accept');
  try {
    const record = acceptSample<Resource<Stage>>('039');
    const stage = record.data;
    if (stage?.mode !== 'delegate') throw new Error('Expected a delegated stage in accept/039.json');
    const path = `reports/${'quarterly'.repeat(8)}.csv`;
    const sha256 = '7f'.repeat(32);
    stage.scratch_workspace_id = stage.stage_run_id;
    stage.scratch_acceptance_sha256 = 'ae'.repeat(32);
    stage.candidate = stage.integration = stage.test_attempt = stage.review_round_id = null;
    stage.can_integrate = stage.candidate_verified = stage.tests_passed = stage.review_satisfied = false;
    stage.leaves.forEach((leaf, index) => {
      leaf.implementation = leaf.candidate = leaf.task_run_id = null;
      leaf.candidate_verified = false;
      leaf.scratch_delivery = {
        verified: true, status: 'completed', root: '/artifacts',
        artifacts: [{ path: index ? 'summary.csv' : path, sha256: index ? 'ca'.repeat(32) : sha256, bytes: 8 }],
      };
    });
    await page.route('**/api/**', async (route) => {
      const url = new URL(route.request().url()).pathname;
      if (url === '/api/jobs') await route.fulfill({ json: { items: [] } });
      else if (url === '/api/workspace') await route.fulfill({ json: acceptSample('006') });
      else if (url === `/api/resources/stage/${record.id}`) await route.fulfill({ json: record });
      else await route.fulfill({ status: 404, json: { error: { code: 'not_found', message: url } } });
    });
    await page.setViewportSize({ width: 390, height: 844 });
    await page.goto(`${env.url}/stages/${record.id}`);
    for (const english of [false, true]) {
      if (english) await page.getByRole('radio', { name: 'English' }).click();
      await expect(page.getByRole('heading', { name: english ? 'Gates' : '门槛', exact: true })).toBeVisible();
      await page.evaluate(() => document.fonts.ready.then(() => undefined));
      for (const width of [390, 320, 1280]) {
        await page.setViewportSize({ width, height: 844 });
        await settleFrames(page);
        for (const text of [path, sha256, stage.scratch_acceptance_sha256]) {
          await expect(page.getByText(text, { exact: true })).toBeVisible();
        }
        const overflow = await page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth);
        expect.soft(overflow, `${english ? 'en' : 'zh'} ${width}`).toBe(0);
      }
    }
  } finally {
    await env.stop();
  }
});

test('阶段领取默认值：工作区与计划两种返回顺序，以及失效的旧默认值', async ({ browser }) => {
  const env = await OfflineEnv.start('accept');
  try {
    const workspace = acceptSample<Workspace>('006');
    for (const role of workspace.presets.roles) {
      role.candidates = [{ provider: 'codex', family: 'Astra', model: ASTRA.model, efforts: [ASTRA.effort] }];
    }
    const lead = { model: ASTRA.model, effort: ASTRA.effort };
    const plan = acceptSample<Resource<ProjectPlan>>('016');
    const planId = plan.id;
    const receipts = [];
    let net: NetworkLog | null = null;
    for (const [first, stale] of [['workspace', false], ['plan', false], ['plan', true]] as const) {
      workspace.defaults!.sol = stale ? { model: 'gpt-6.2-sol', effort: 'low' } : lead;
      workspace.defaults!.card_review = stale ? { provider: 'claude', model: 'claude-opus-5-5', effort: 'high' } : ASTRA;
      const page = await browser.newPage();
      net = new NetworkLog(page);
      const gate = requestGate();
      const order: string[] = [];
      try {
        await page.route('**/api/**', async (route) => {
          const path = new URL(route.request().url()).pathname;
          if (path === '/api/workspace') {
            if (first !== 'workspace') await gate.promise;
            if (!order.includes('workspace')) order.push('workspace');
            await route.fulfill({ json: workspace });
          } else if (path === `/api/resources/project-plan/${planId}`) {
            if (first !== 'plan') await gate.promise;
            if (!order.includes('plan')) order.push('plan');
            await route.fulfill({ json: plan });
          } else if (path === `/api/resources/project-stages/${planId}`) {
            await route.fulfill({ json: { kind: 'project-stages', id: planId, data: { plan_id: planId, stages: [] }, artifacts: [] } });
          } else if (path.startsWith('/api/resources/project/')) {
            await route.fulfill({ json: acceptSample('013') });
          } else if (path === '/api/jobs' && route.request().method() === 'POST') {
            await route.fulfill({ status: 202, json: { job_id: 'captured', state: 'queued' } });
          } else if (path === '/api/jobs') {
            await route.fulfill({ json: { items: [] } });
          } else {
            await route.fulfill({ status: 404, json: { error: { code: 'not_found', message: path } } });
          }
        });

        const firstResponse = page.waitForResponse((r) => new URL(r.url()).pathname === (first === 'workspace' ? '/api/workspace' : `/api/resources/project-plan/${planId}`));
        await page.goto(`${env.url}/plans/${planId}`);
        await (await firstResponse).finished();
        if (first === 'plan') await expect(page.getByRole('heading', { name: plan.data!.document!.title })).toBeVisible();
        await settleFrames(page);
        gate.resolve();
        const row = page.locator('.stage-list > li').filter({ has: page.locator('code', { hasText: /^amount$/ }) });
        await expectRole(row, '卡片复核');
        await expectRole(row, '阶段负责人');
        const submission = page.waitForRequest((r) => r.method() === 'POST' && new URL(r.url()).pathname === '/api/jobs');
        await row.getByRole('button', { name: '领取这个阶段' }).click();
        const body = (await submission).postDataJSON();
        expect(order.slice(0, 2)).toEqual(first === 'plan' ? ['plan', 'workspace'] : ['workspace', 'plan']);
        expect(body).toMatchObject({
          action: 'project.stage.start',
          args: { stage_id: 'amount', sol: lead, card_review: ASTRA },
        });
        receipts.push({ order, stale, payload: body });
      } finally {
        gate.resolve();
        await page.close();
      }
    }
    await net?.record('plan-default-order', { result: 'passed', receipts });
  } finally {
    await env.stop();
  }
});

function bootReadCycle() {
  return {
    list: requestGate(),
    polled: requestGate(),
    finish: requestGate(),
    requests: [] as string[],
  };
}

test('恢复读取：直接打开或刷新阶段、任务和 diff 时，等初始作业列表与活动作业结束', async ({ context }) => {
  const env = await OfflineEnv.start('accept');
  let net: NetworkLog | null = null;
  const receipts = [];
  try {
    const stage = acceptSample<Resource<unknown>>('027');
    const task = acceptSample<Resource<unknown>>('019');
    const routes = [
      { path: `/stages/${stage.id}`, locking: `/api/resources/stage/${stage.id}`, data: stage },
      { path: `/tasks/${task.id}`, locking: `/api/resources/task/${task.id}`, data: task },
      { path: `/diffs/task/${task.id}`, locking: `/api/diffs/task/${task.id}`, data: acceptSample('020') },
    ];
    for (const { path, locking, data } of routes) {
      const page = await context.newPage();
      net = new NetworkLog(page);
      let cycle = bootReadCycle();
      await page.route('**/api/**', async (route) => {
        const { list, polled, finish, requests } = cycle;
        const requestPath = new URL(route.request().url()).pathname;
        if (isLockingRead(requestPath)) requests.push(requestPath);
        if (requestPath === '/api/jobs') {
          requests.push('GET list');
          await list.promise;
          requests.push('restore running');
          await route.fulfill({ json: { items: [held] } });
        } else if (requestPath === '/api/jobs/held') {
          polled.resolve();
          await finish.promise;
          requests.push('finish');
          await route.fulfill({ json: cancelled });
        } else if (requestPath === '/api/workspace') {
          await route.fulfill({ json: acceptSample('006') });
        } else if (requestPath === locking) {
          await route.fulfill({ json: data });
        } else {
          await route.fulfill({ status: 404, json: { error: { code: 'not_found', message: requestPath } } });
        }
      });
      try {
        for (const reload of [false, true]) {
          if (reload) {
            cycle = bootReadCycle();
            await page.reload();
          } else {
            await page.goto(`${env.url}${path}`);
          }
          const { list, polled, finish, requests } = cycle;
          await expect.poll(() => requests, { message: `${path}, reload=${reload}` }).toContain('GET list');
          await settleFrames(page);
          expect(requests.filter(isLockingRead)).toEqual([]);

          list.resolve();
          await expect(page.getByText('作业运行中，结束后可读', { exact: true })).toBeVisible();
          await polled.promise;
          expect(requests.filter(isLockingRead)).toEqual([]);

          const unlocked = page.waitForResponse((r) => new URL(r.url()).pathname === locking && r.ok());
          finish.resolve();
          await unlocked;
          await expect(page.getByText('作业运行中，结束后可读', { exact: true })).toHaveCount(0);
          await settled(page);
          receipts.push({ path, reload, requests: [...requests] });
        }
        await net.ready();
        expect(net.lockViolations()).toEqual([]);
      } finally {
        cycle.list.resolve();
        cycle.finish.resolve();
        await page.close();
      }
    }
    await net?.record('boot-locks', { result: 'passed', receipts });
  } catch (error) {
    await net?.record('boot-locks', { result: 'failed', receipts, error: String(error) });
    throw error;
  } finally {
    await env.stop();
  }
});

test('取消作业：终态先于旧轮询返回，之后仍能提交新作业', async ({ page }) => {
  const env = await OfflineEnv.start('accept');
  const net = new NetworkLog(page);
  const oldPoll = requestGate();
  const receivedFirst = requestGate();
  try {
    const events: string[] = [];
    let polls = 0;
    await page.route('**/api/**', async (route) => {
      const { pathname } = new URL(route.request().url());
      if (pathname === '/api/jobs/held') {
        polls += 1;
        if (polls === 1) {
          events.push('old poll started');
          receivedFirst.resolve();
          await oldPoll.promise;
          events.push('old poll returns running');
          await route.fulfill({ json: held });
        } else {
          events.push('cancel poll returns finished');
          await route.fulfill({ json: cancelled });
        }
      } else if (pathname === '/api/jobs/held/cancel') {
        await route.fulfill({ json: { job_id: 'held', state: 'cancelling' } });
      } else if (pathname === '/api/jobs' && route.request().method() === 'POST') {
        expect(route.request().postDataJSON()).toMatchObject({ action: 'project.confirm' });
        events.push('follow-up submitted');
        await route.fulfill({ status: 202, json: { job_id: 'next', state: 'queued' } });
      } else if (pathname === '/api/jobs') {
        await route.fulfill({ json: { items: [held] } });
      } else if (pathname === '/api/jobs/next') {
        await route.fulfill({ json: { ...held, job_id: 'next', action: 'project.confirm', state: 'finished', exit_code: 0 } });
      } else if (pathname === '/api/workspace') {
        await route.fulfill({ json: acceptSample('006') });
      } else {
        await route.fulfill({ json: { items: [] } });
      }
    });

    await page.goto(`${env.url}/new`);
    await page.getByLabel('原始目标').fill('Confirm a new goal after the previous job is cancelled.');
    await receivedFirst.promise;
    await page.locator('.job-bar').getByRole('button', { name: '取消作业' }).click();
    await expect(page.locator('.job-bar')).toContainText('已取消');
    const stale = page.waitForResponse(async (r) => new URL(r.url()).pathname === '/api/jobs/held' && ((await r.json()) as Job).state === 'running');
    oldPoll.resolve();
    await (await stale).finished();
    await settleFrames(page);
    await expect(page.locator('.job-bar')).toContainText('已取消');
    await expect(page.locator('html')).toHaveAttribute('data-job', 'none');

    const confirm = page.getByRole('button', { name: '直接确认为目标' });
    await expect(confirm).toBeEnabled();
    page.once('dialog', (dialog) => void dialog.accept());
    const started = page.waitForResponse((r) => new URL(r.url()).pathname === '/api/jobs' && r.request().method() === 'POST' && r.status() === 202);
    await confirm.click();
    await started;
    await expect(page).toHaveURL(/\/jobs\/next$/);
    expect(events).toEqual(['old poll started', 'cancel poll returns finished', 'old poll returns running', 'follow-up submitted']);
    await net.record('cancel-poll-order', { result: 'passed', events, polls });
  } catch (error) {
    await net.record('cancel-poll-order', { result: 'failed', error: String(error) });
    throw error;
  } finally {
    oldPoll.resolve();
    await env.stop();
  }
});
