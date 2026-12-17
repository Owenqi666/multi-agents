// The recorded browser walks do not all include a run list or a complete job list.
import { cleanup, render, screen, waitFor } from '@testing-library/react';
import { expect, it } from 'vitest';
import { setTransport } from '../api/client';
import { jobs } from '../api/jobs';
import type { Job } from '../api/types';
import { setLangForTest } from '../i18n';
import { MockTransport, scenarios } from '../mock/transport';
import { HomePage } from '../pages/HomePage';
import { JobsPage } from '../pages/JobPages';
import { fakeTransport } from './fake';

const retry = '/jobs/10000350000000000000000000000000';
const cancelled = '/jobs/100002a0000000000000000000000000';
const interrupted = '/jobs/100002f0000000000000000000000000';

async function start(scenario: string, at?: number) {
  const recording = new MockTransport(scenario, at);
  setTransport(recording);
  await jobs.init();
  return recording;
}

it.skipIf(!scenarios().includes('dual-partial')).each(['zh', 'en'] as const)('links to both recorded attempts, on the same job (%s)', async (language) => {
  setLangForTest(language);
  await start('dual-partial');
  render(<HomePage />);
  const links = await screen.findAllByRole('link', { name: language === 'zh' ? /补跑前|补跑后/ : /Before the retry|After the retry/ });
  expect(links.map((link) => link.getAttribute('href'))).toEqual([49, 54].map((at) => retry + '?mock=dual-partial&at=' + at));
  expect(screen.queryByText(/刷新最近的记录失败|Refreshing the Recent records failed/)).toBeNull();
  expect(screen.getByRole('link', { name: language === 'zh' ? '交付摘要' : 'Delivery summary' }).getAttribute('href'))
    .toBe('/integrations/10000330000000000000000000000000?mock=dual-partial&at=61');
});

it.skipIf(!scenarios().includes('dual-partial'))('never jumps ahead of the current replay position', async () => {
  await start('dual-partial', 49);
  render(<HomePage />);
  expect((await screen.findByRole('link', { name: /补跑前/ })).getAttribute('href')).toBe(retry + '?mock=dual-partial&at=49');
  expect(screen.queryByRole('link', { name: /补跑后|交付摘要/ })).toBeNull();
});

it.skipIf(!scenarios().includes('cancel'))('shows cancellation separately from interruption', async () => {
  await start('cancel');
  render(<HomePage />);
  expect((await screen.findByRole('link', { name: '已取消的作业' })).getAttribute('href')).toBe(cancelled + '?mock=cancel&at=49');
  expect(screen.getByRole('link', { name: '重启时中断的作业' }).getAttribute('href')).toBe(interrupted + '?mock=cancel&at=55');
  expect(screen.queryByText(/刷新最近的记录失败/)).toBeNull();
});

it.skipIf(!scenarios().includes('cancel'))('shows recorded jobs without polling them and prefers the replay for a repeated id', async () => {
  await start('cancel');
  render(<JobsPage />);
  const links = () => Array.from(document.querySelectorAll<HTMLAnchorElement>('.job-list-action'), (a) => a.pathname);
  await waitFor(() => expect(links()).toHaveLength(15));
  expect(links()).toEqual(expect.arrayContaining([cancelled, interrupted]));
  expect(screen.getByText('已取消')).toBeTruthy();
  expect(screen.getByText('已中断')).toBeTruthy();
  expect(jobs.getState().active).toBeNull();
  cleanup();
  const result = await jobs.submit('task.run', {});
  expect(result).toHaveProperty('job.job_id', cancelled.slice(6));
  expect(jobs.getState().active?.state).toBe('queued');
  render(<JobsPage />);
  await waitFor(() => expect(links()).toHaveLength(15));
  expect(links()[0]).toBe(cancelled);
  expect(new Set(links()).size).toBe(15);
  expect(screen.getByText('排队中')).toBeTruthy();
  expect(screen.queryByText('已取消')).toBeNull();
});

it.skipIf(!scenarios().includes('cancel'))('distinguishes a missing job list from a genuinely empty live workspace', async () => {
  await start('cancel', 49);
  render(<JobsPage />);
  expect(await screen.findByText(/没有录制作业列表/)).toBeTruthy();
  expect(screen.queryByText('还没有作业')).toBeNull();
  expect(jobs.getState().active).toBeNull();
  cleanup();
  setTransport(fakeTransport({ '/jobs': { items: [] } }));
  render(<JobsPage />);
  expect(screen.getByText('还没有作业')).toBeTruthy();
  expect(screen.queryByText(/没有录制作业列表/)).toBeNull();
});

it('keeps the ordinary missing-record diagnostic outside a recording', async () => {
  setTransport(fakeTransport({ '/jobs': { items: [] }, '/attention': { items: [], complete: true } }));
  await jobs.init();
  render(<HomePage />);
  expect(await screen.findByText(/刷新最近的记录失败/)).toBeTruthy();
  expect(screen.queryByText('录制片段')).toBeNull();
});

const haveEndings = scenarios().includes('rework') && scenarios().includes('cancel');
it.skipIf(!haveEndings).each([['rework', 68, 'integration.rework'], ['cancel', 41, 'task.run']] as const)(
  'declines a submission without a recorded end in %s at step %d', async (name, at, action) => {
    const t = await start(name, at);
    await expect(t.post('/jobs', { action, args: {} })).rejects.toMatchObject({ code: 'invalid_request', message: expect.stringContaining('还没有录制到作业结束') });
    expect(await t.get('/jobs')).toEqual({ items: [] });
    expect(jobs.idle).toBe(true);
  },
);

it.skipIf(!scenarios().includes('cancel'))('does not start polling an old running snapshot on a repeated request', async () => {
  await start('cancel', 42);
  // The second recorded submission was busy with the first job. Neither has an ending yet.
  await expect(jobs.submit('task.run', {})).rejects.toMatchObject({ code: 'invalid_request' });
  await expect(jobs.submit('task.run', {})).rejects.toMatchObject({ code: 'invalid_request' });
  expect(jobs.getState().active).toBeNull();
  expect(jobs.idle).toBe(true);
});

it.skipIf(!haveEndings)('replays complete, cancelled and interrupted endings without inventing a success', async () => {
  const task = new MockTransport('cancel');
  const inspect = async (t: MockTransport, action: string) => {
    const { job_id } = await t.post<{ job_id: string }>('/jobs', { action, args: {} });
    const path = '/jobs/' + job_id;
    const states = [];
    for (let n = 0; n < 5; n++) states.push(await t.get<Job>(path));
    expect(states.slice(0, 4).map((x) => x.state)).toEqual(['queued', 'running', 'running', 'running']);
    return states.at(-1);
  };
  expect(await inspect(task, 'task.run')).toMatchObject({ state: 'finished', exit_code: 130 });
  await expect(inspect(task, 'task.run')).rejects.toMatchObject({ status: 409 });
  expect(await inspect(task, 'task.run')).toMatchObject({ state: 'interrupted', exit_code: null });
  expect(await inspect(new MockTransport('rework', 69), 'integration.rework')).toMatchObject({ state: 'finished', exit_code: 0 });
});
