import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { api } from '../api/client';
import { JobCenter } from '../api/jobs';
import type { Job } from '../api/types';

const job = (job_id: string, state: Job['state'], provider?: string): Job => ({
  job_id, state, action: provider ? 'environment.refresh' : 'project.plan',
  args: provider ? { provider } : {}, exit_code: state === 'finished' ? 0 : null, error: null, result: null,
});
let center: JobCenter;
let items: Job[];
beforeEach(async () => {
  vi.useFakeTimers();
  items = [];
  vi.spyOn(api, 'jobs').mockImplementation(async () => ({ items }));
  center = new JobCenter();
  await center.init();
});
afterEach(() => {
  center.reset();
  vi.useRealTimers();
  vi.restoreAllMocks();
});

it('adopts jobs started elsewhere and polls once per ID after multiple list refreshes', async () => {
  const read = vi.spyOn(api, 'job').mockImplementation(async (id) => job(id, 'finished', id === 'e' ? 'codex' : undefined));
  items = [job('external', 'running'), job('e', 'queued', 'codex')];
  await center.refreshRecent();
  await center.refreshRecent();
  expect(center.idle).toBe(false);
  expect(center.getState().environment.codex?.job_id).toBe('e');
  await vi.advanceTimersByTimeAsync(2200);
  expect(read).toHaveBeenCalledTimes(2);
  expect(center.idle).toBe(true);
  expect(center.getState().environment).toEqual({});
  expect(center.getState().generation).toBe(2);
  await center.refreshRecent();
  expect(center.getState().recent.map((item) => item.state)).toEqual(['finished', 'finished']);
  expect(center.idle).toBe(true);
  await vi.advanceTimersByTimeAsync(1100);
  expect(read).toHaveBeenCalledTimes(2);
});

it('settles a watched job from the list and drops a late poll', async () => {
  let release!: (value: Job) => void;
  const delayed = new Promise<Job>((resolve) => { release = resolve; });
  vi.spyOn(api, 'job').mockResolvedValueOnce(job('a', 'cancelling')).mockReturnValueOnce(delayed);
  const onPoll = vi.fn();
  center.onPoll(onPoll);
  await center.track('a');
  items = [job('a', 'running')];
  await center.refreshRecent();
  expect(center.getState().recent[0]?.state).toBe('cancelling');
  await vi.advanceTimersByTimeAsync(1000);
  const waiting = center.waitFor('a');
  items = [job('a', 'finished')];
  await center.refreshRecent();
  expect(center.idle).toBe(true);
  expect(await waiting).toEqual(items[0]);
  release(job('a', 'running'));
  await vi.advanceTimersByTimeAsync(1000);
  expect(center.idle).toBe(true);
  expect(onPoll).not.toHaveBeenCalled();
  expect(center.getState().generation).toBe(1);
});

it('ignores an older list after a newer response or a new local receipt', async () => {
  for (const source of ['list', 'submit']) {
    let complete!: (value: {items: Job[]}) => void;
    const delayed = new Promise<{items: Job[]}>((resolve) => { complete = resolve; });
    vi.mocked(api.jobs).mockReturnValueOnce(delayed);
    const old = center.refreshRecent();
    if (source === 'list') {
      items = [job('b', 'finished')];
      await center.refreshRecent();
    } else {
      vi.spyOn(api, 'submit').mockResolvedValue({ job_id: 'c', state: 'queued' });
      await center.submit('project.plan', {});
    }
    complete({ items: [job('a', 'running')] });
    await old;
    expect(center.getState().recent[0]?.job_id).toBe(source === 'list' ? 'b' : 'c');
    expect(center.getState().active?.job_id).toBe(source === 'list' ? undefined : 'c');
  }
});

it('does not remove a newer provider check when an older one settles', async () => {
  vi.spyOn(api, 'job').mockImplementation(async (id) => job(id, id === 'old' ? 'finished' : 'running', 'codex'));
  items = [job('old', 'running', 'codex')];
  await center.refreshRecent();
  items = [job('new', 'running', 'codex')];
  await center.refreshRecent();
  await vi.advanceTimersByTimeAsync(1100);
  expect(center.getState().environment.codex?.job_id).toBe('new');
  expect(center.getState().generation).toBe(1);
});

it('does not open a second polling loop while a slow read is pending', async () => {
  let release!: (value: Job) => void;
  const delayed = new Promise<Job>((resolve) => { release = resolve; });
  const read = vi.spyOn(api, 'job').mockReturnValue(delayed);
  items = [job('slow', 'running')];
  await center.refreshRecent();
  await vi.advanceTimersByTimeAsync(1100);
  await center.refreshRecent();
  await vi.advanceTimersByTimeAsync(2000);
  expect(read).toHaveBeenCalledTimes(1);
  release(job('slow', 'finished'));
  await vi.advanceTimersByTimeAsync(1100);
  expect(read).toHaveBeenCalledTimes(1);
  expect(center.idle).toBe(true);
});
