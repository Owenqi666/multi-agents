import { webcrypto } from 'node:crypto';
import { StrictMode, useEffect } from 'react';
import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, expect, it, vi } from 'vitest';
import { api, setTransport } from '../api/client';
import { ENVIRONMENT_ACTION, jobs } from '../api/jobs';
import { ApiError } from '../api/transport';
import type { Job } from '../api/types';
import { useWorkspace, WorkspaceProvider } from '../api/workspace';
import { EnvironmentHint } from '../components/RoleModel';
import { OnboardingPanel, useOnboarding } from '../pages/Onboarding';
import { fakeTransport } from './fake';

const args = { provider: 'codex' };
const check = (job_id: string, state: Job['state'] = 'finished'): Job => ({
  job_id, state, action: ENVIRONMENT_ACTION, args, result: null, error: null, exit_code: null,
});

afterEach(() => {
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
  sessionStorage.clear();
});

it.each(['finished', 'interrupted'] as const)('refreshes once when a lost 202 is first observed as %s and replayed', async (state) => {
  const keys: (string | null)[] = [];
  const done = check('new', state);
  const history = [check('previous'), check('older', 'interrupted')];
  vi.stubGlobal('crypto', webcrypto);
  vi.stubGlobal('fetch', async (path: string, options: RequestInit) => {
    if (path !== '/api/jobs') throw new Error('Unexpected poll');
    if (options.method !== 'POST') return Response.json({ items: keys.length ? [done, ...history] : history });
    keys.push(new Headers(options.headers).get('Idempotency-Key'));
    if (keys.length === 1) throw new Error('Lost response');
    // The bridge replays the original 202 even when GET already saw completion.
    return Response.json({ job_id: done.job_id, state: 'queued' }, { status: 202 });
  });
  const send = () => jobs.submit(ENVIRONMENT_ACTION, args, '/repository');
  await jobs.init();
  await jobs.refreshRecent();
  expect(jobs.getState()).toMatchObject({ generation: 0, settling: false });
  await expect(send()).rejects.toMatchObject({ code: 'confirmation_unknown' });
  await jobs.refreshRecent();
  const reached = jobs.getState().generation;
  await jobs.refreshRecent();
  const receipt = await send();
  expect(keys).toHaveLength(2);
  expect(keys[0]).toBeTruthy();
  expect(keys[1]).toBe(keys[0]);
  expect(receipt).toMatchObject({ job: { job_id: done.job_id } });
  expect(await jobs.waitFor(done.job_id)).toEqual(done);
  expect(reached).toBe(1);
  expect(jobs.getState()).toMatchObject({ generation: 1, environment: {}, active: null, recent: [done, ...history] });
});

it('ignores a superseded list and older history behind an already listed check', async () => {
  const history = check('known');
  const fresh = check('fresh');
  const list = vi.spyOn(api, 'jobs').mockResolvedValue({ items: [history] });
  await jobs.init();
  let reply!: (value: { items: Job[] }) => void;
  list.mockReturnValueOnce(new Promise((resolve) => { reply = resolve; }));
  const stale = jobs.refreshRecent();
  list.mockResolvedValue({ items: [fresh, history, check('backfill')] });
  await jobs.refreshRecent();
  reply({ items: [check('stale'), check('fresh', 'running')] });
  await stale;
  expect(jobs.getState().generation).toBe(1);
  expect(jobs.getState().recent[0]).toEqual(fresh);
  expect(jobs.getState().environment).toEqual({});
});

function Setup() {
  useEffect(() => { void jobs.init(); }, []);
  const { data } = useWorkspace();
  const onboarding = useOnboarding('', null);
  return <><EnvironmentHint ws={data} /><OnboardingPanel read={onboarding} /></>;
}

it('re-reads both the role catalog and onboarding after a failed check without resubmitting', async () => {
  const history = check('initial');
  const done = { ...check('failed'), error: { code: 'check_failed', message: 'Probe failed' } };
  let failed = false;
  const role = { id: 'advisor', candidates: [{ provider: 'codex', model: 'gpt-6.3-astra', efforts: ['ultra'] }] };
  const service = fakeTransport({
    '/jobs': () => ({ items: failed ? [done, history] : [history] }),
    '/workspace': () => ({ repository: '/repository', read_only: false, presets: { roles: failed ? [] : [role] } }),
    '/workspace/onboarding': () => ({
      rules: { status: 'ready', path: '.multi-agent/rules.yaml' },
      providers: { codex: { status: failed ? 'check_failed' : 'ready' } },
    }),
  }, {
    '/jobs': () => {
      failed = true;
      return new ApiError(0, 'confirmation_unknown', 'Lost response');
    },
  });
  setTransport(service);
  const mount = () => render(<StrictMode><WorkspaceProvider><Setup /></WorkspaceProvider></StrictMode>);
  const view = mount();
  const button = await screen.findByRole<HTMLButtonElement>('button', { name: '重新检查 Codex' });
  await waitFor(() => expect(button.disabled).toBe(false));
  const count = (call: string) => service.calls.filter((value) => value === call).length;
  const reads = () => [count('GET /workspace'), count('GET /workspace/onboarding')];
  const before = reads();
  expect(count('GET /jobs')).toBe(1);
  expect(screen.queryByRole('button', { name: '检查 Codex 环境' })).toBeNull();
  fireEvent.click(button);
  await screen.findByRole('alert');
  expect(await screen.findByText('检查失败')).toBeTruthy();
  expect(screen.getByRole('button', { name: '检查 Codex 环境' })).toBeTruthy();
  expect(reads()).toEqual(before.map((value) => value + 1));
  view.unmount();
  await act(async () => jobs.refreshRecent());
  expect(reads()).toEqual(before.map((value) => value + 1));
  mount();
  expect(await screen.findByText('检查失败')).toBeTruthy();
  await act(async () => jobs.refreshRecent());
  expect(jobs.getState().generation).toBe(1);
  expect(count('POST /jobs environment.refresh')).toBe(1);
});

it('keeps a disjoint older list quiet without missing a newer window of 50 jobs', async () => {
  const dated = (second: number) => ({ ...check(String(second)), created_at: new Date(second * 1000).toISOString() });
  const list = vi.spyOn(api, 'jobs').mockResolvedValue({ items: [dated(30)] });
  await jobs.init();
  list.mockResolvedValueOnce({ items: [dated(10)] }).mockResolvedValueOnce({ items: [dated(15)] });
  await jobs.refreshRecent();
  await jobs.refreshRecent();
  expect(jobs.getState().generation).toBe(0);
  const newest = Array.from({ length: 50 }, (_, i) => ({ ...dated(80 - i), action: i === 49 ? ENVIRONMENT_ACTION : 'project.plan' }));
  list.mockResolvedValue({ items: newest });
  await jobs.refreshRecent();
  await jobs.refreshRecent();
  expect(jobs.getState().generation).toBe(1);
});

it('keeps history quiet on reload but invalidates once for an explicitly recovered check', async () => {
  const newer = check('newer', 'running');
  const prior = check('prior');
  vi.spyOn(api, 'jobs').mockResolvedValue({ items: [newer, prior] });
  vi.spyOn(api, 'submit').mockResolvedValue({ job_id: prior.job_id, state: 'queued' });
  await jobs.init();
  expect(jobs.getState()).toMatchObject({ generation: 0, settling: false });
  expect(await jobs.waitFor(prior.job_id)).toEqual(prior);
  expect(jobs.getState().generation).toBe(0);
  await jobs.submit(ENVIRONMENT_ACTION, args);
  await jobs.submit(ENVIRONMENT_ACTION, args);
  expect(jobs.getState()).toMatchObject({
    active: null, generation: 1, environment: { codex: newer }, recent: [newer, prior],
  });
});
