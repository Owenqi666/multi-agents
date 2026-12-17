// Mock mode replays the bridge's recorded samples. Runs when samples are present
// (docs/web-api/samples after T-0069, or SAMPLES_DIR); skipped otherwise.
import { describe, expect, it } from 'vitest';
import { ApiError, UnrecordedRead } from '../api/transport';
import type { Diff, Job, Onboarding, Resource, RunItem } from '../api/types';
import { MockTransport, scenarios } from './transport';

const have = scenarios().includes('accept');

describe.skipIf(!have)('mock mode', () => {
  it('answers recorded reads and plays a job through its fixed timeline', async () => {
    const t = new MockTransport('accept');
    const ws = await t.get<{ head: string }>('/workspace');
    expect(ws.head).toBeTruthy();
    const receipt = await t.post<{ job_id: string }>('/jobs', { action: 'integration.test', args: {} });
    const states: string[] = [];
    for (let i = 0; i < 6; i++) states.push((await t.get<Job>(`/jobs/${receipt.job_id}`)).state);
    expect(states).toEqual(['queued', 'running', 'running', 'running', 'finished', 'finished']);
  });

  it('turns a cancel into cancelling and then a finish with exit code 130', async () => {
    const t = new MockTransport('accept');
    const { job_id } = await t.post<{ job_id: string }>('/jobs', { action: 'task.test', args: {} });
    await t.get<Job>(`/jobs/${job_id}`);
    await t.get<Job>(`/jobs/${job_id}`);
    await t.post(`/jobs/${job_id}/cancel`, {});
    expect((await t.get<Job>(`/jobs/${job_id}`)).state).toBe('cancelling');
    await t.get<Job>(`/jobs/${job_id}`);
    const done = await t.get<Job>(`/jobs/${job_id}`);
    expect(done.state).toBe('finished');
    expect(done.exit_code).toBe(130);
  });
});

const ROUND = '10000360000000000000000000000000';
const PARENT = '10000330000000000000000000000000';
const CHILD = '10000390000000000000000000000000';
const TASK = '10000100000000000000000000000000';

describe.skipIf(!scenarios().includes('rework'))('mock mode: recorded queries', () => {
  it.each([69, 70, 80])('does not substitute a cumulative diff for a missing increment at %d', async (at) => {
    const t = new MockTransport('rework', at);
    await expect(t.get('/diffs/integration/' + CHILD, { against: 'parent' })).rejects.toBeInstanceOf(UnrecordedRead);
  });

  it('keeps both recorded comparisons when the increment arrives', async () => {
    const t = new MockTransport('rework', 81);
    const path = '/diffs/integration/' + CHILD;
    const increment = await t.get<Diff>(path, { against: 'parent' });
    expect(increment.parent_candidate).toBe('200000b000000000000000000000000000000000');
    expect(increment.diff).toContain('status = "draft"');
    expect(increment.diff).not.toContain('banner.js');
    expect((await t.get<Diff>(path)).diff).toContain('banner.js');
    await expect(t.get('/diffs/integration/' + PARENT, { against: 'parent' })).rejects.toBeInstanceOf(UnrecordedRead);
  });

  it('matches the frozen side and filename regardless of parameter order', async () => {
    const t = new MockTransport('rework');
    const file = '/snapshots/300004f000000000000000000000000000000000000000000000000000000000/file';
    const path = 'frontend/status.js';
    await expect(t.get(file, { path, side: 'candidate' })).resolves.toMatchObject({ text: expect.stringContaining('"draft"') });
    await expect.soft(t.get(file, { path, side: 'baseline' })).rejects.toBeInstanceOf(UnrecordedRead);
    await expect.soft(t.get(file, { path: 'frontend/banner.js', side: 'candidate' })).rejects.toBeInstanceOf(UnrecordedRead);
  });

  it('keeps test attempts and log offsets separate, including when the viewer asks for a larger page', async () => {
    const t = new MockTransport('rework');
    const tests = '/resources/task-test/' + TASK;
    const record = await t.get<Resource<unknown>>(tests, { test_attempt: 1, implementation_attempt: 1 });
    const log = '/artifacts/' + record.artifacts.find((a) => a.stream === 'stdout')!.artifact_id;
    const page = await t.get(log, { offset: 0, limit: 4096 });
    expect(page).toMatchObject({ offset: 0, next_offset: null, text: 'Offline build wrote artifact.bin\n' });
    await expect(t.get(log, { offset: 0, limit: 8192 })).resolves.toEqual(page);
    await expect(t.get(log)).resolves.toEqual(page);
    await expect.soft(t.get(log, { offset: 1, limit: 8192 })).rejects.toBeInstanceOf(UnrecordedRead);
    await expect.soft(t.get(log, { offset: 0, limit: 4 })).rejects.toBeInstanceOf(UnrecordedRead);
    await expect.soft(t.get(tests, { implementation_attempt: 1, test_attempt: 2 })).rejects.toBeInstanceOf(UnrecordedRead);
    await expect.soft(t.get(tests, { implementation_attempt: 2, test_attempt: 1 })).rejects.toBeInstanceOf(UnrecordedRead);
  });

  it('can show recorded details with optional fields absent, but cannot supply missing history', async () => {
    const t = new MockTransport('rework');
    await expect(t.get('/resources/review/' + ROUND, { session_logs: 1 })).resolves.toMatchObject({ id: ROUND });
    await expect(t.get('/resources/task/' + TASK, { implementation: 1, session_logs: 1 })).resolves.toMatchObject({ id: TASK });
    await expect(t.get('/resources/plan/10000400000000000000000000000000', { implementation: 1 })).resolves.toMatchObject({ data: { phase: 'ready' } });
    await expect(t.get('/resources/goal/goal-10000080000000000000000000000000', { owner: 1 })).resolves.toMatchObject({ kind: 'goal' });
    await expect.soft(t.get('/resources/review/' + ROUND, { history: 1, session_logs: 1 })).rejects.toBeInstanceOf(UnrecordedRead);
    await expect.soft(t.get('/resources/integration/' + PARENT, { history: 1 })).rejects.toBeInstanceOf(UnrecordedRead);
  });

  it('filters only a recorded full list and keeps the original intact', async () => {
    const t = new MockTransport('rework');
    const all = await t.get<{ items: RunItem[] }>('/runs');
    const items = all.items.filter((item) => item.kind === 'project');
    expect(items).toHaveLength(1);
    await expect.soft(t.get('/runs', { kind: 'project' })).resolves.toEqual({ items });
    await expect(t.get('/runs')).resolves.toEqual(all);
    await expect(t.get('/runs', { kind: 'project', offset: 1 })).rejects.toBeInstanceOf(UnrecordedRead);
  });
});

it.skipIf(!scenarios().includes('dual-partial')).each([[51, 1], [55, 2]])('uses the recorded review at step %d for history and detail', async (at, attempt) => {
  const t = new MockTransport('dual-partial', at);
  const path = '/resources/review/' + ROUND;
  const data = { seats: [{ current_attempt: attempt }, { current_attempt: 1 }] };
  await expect(t.get(path, { history: 1 })).resolves.toMatchObject({ data: { ...data, history: expect.any(Array) } });
  await expect(t.get(path, { session_logs: 1 })).resolves.toMatchObject({ data });
  await expect(t.get(path, { history: 2 })).rejects.toBeInstanceOf(UnrecordedRead);
});

it.skipIf(!have)('recognizes the recorded HEAD but never borrows its rules for another baseline', async () => {
  const t = new MockTransport('accept');
  const path = '/workspace/onboarding';
  const check = await t.get<Onboarding>(path);
  expect(check).toMatchObject({ baseline: check.head, rules: { status: 'ready' } });
  for (const baseline of ['HEAD', check.head, 'main']) await expect(t.get(path, { baseline })).resolves.toEqual(check);
  await expect.soft(t.get(path, { baseline: '200000b000000000000000000000000000000000' })).rejects.toBeInstanceOf(UnrecordedRead);
  await expect.soft(t.get(path, { baseline: 'HEAD', other: 1 })).rejects.toBeInstanceOf(UnrecordedRead);
});

type Findings = { groups: { members: { seat: string; anchor: unknown; activity: { kind: string; decision?: string; reason?: string }[] }[] }[] };
const seat1 = (f: Findings) => f.groups.flatMap((g) => g.members).find((m) => m.seat === 'seat-1')!;

describe.skipIf(!scenarios().includes('rework'))('mock mode: writes move the replay forward', () => {
  it('replays only the recorded judgement, and then reads what the recording read after it', async () => {
    const t = new MockTransport('rework', 56);
    const before = seat1(await t.get<Findings>(`/reviews/${ROUND}/findings`));
    expect(before.activity).toEqual([]);
    // Not what was recorded: refused, in words that say this is a demonstration and what it holds.
    const refused = await t.post(`/reviews/${ROUND}/decisions`, { anchor: before.anchor, decision: 'disputed', reason: 'Something else.' }).catch((e: unknown) => e);
    expect(refused).toBeInstanceOf(ApiError);
    expect((refused as ApiError).status).toBe(400);
    expect((refused as ApiError).message).toContain('The candidate still shows draft.');
    expect(seat1(await t.get<Findings>(`/reviews/${ROUND}/findings`)).activity).toEqual([]);
    // The recorded one: its 201 answer, and the findings as they were read after it.
    const entry = await t.post<{ kind: string; decision: string }>(`/reviews/${ROUND}/decisions`, { anchor: before.anchor, decision: 'confirmed', reason: 'The candidate still shows draft.' });
    expect(entry).toMatchObject({ kind: 'decision', decision: 'confirmed' });
    expect(seat1(await t.get<Findings>(`/reviews/${ROUND}/findings`)).activity.map((a) => a.kind)).toEqual(['decision']);
    // A judgement on a finding the recording never judged.
    const unknown = await t.post(`/reviews/${ROUND}/decisions`, { anchor: { ...(before.anchor as object), seat: 'seat-9' }, decision: 'confirmed', reason: 'x' }).catch((e: unknown) => e);
    expect((unknown as ApiError).code).toBe('invalid_request');
  });

  it('replays a follow-up only for the recorded finding and question, and leaves the reads where they are', async () => {
    const early = new MockTransport('rework', 58);
    const anchor = seat1(await early.get<Findings>(`/reviews/${ROUND}/findings`)).anchor;
    const recorded = 'Which status does the frozen candidate expose?';
    // The recording has not reached that submission yet.
    const tooEarly = await early.post('/jobs', { action: 'review.followup', args: { review_anchor: anchor, question: recorded } }).catch((e: unknown) => e);
    expect((tooEarly as ApiError).message).toContain('这是演示。');
    const t = new MockTransport('rework', 61);
    const other = await t.post('/jobs', { action: 'review.followup', args: { review_anchor: anchor, question: 'Something else?' } }).catch((e: unknown) => e);
    expect((other as ApiError).code).toBe('invalid_request');
    expect((other as ApiError).message).toContain(recorded);
    const elsewhere = await t.post('/jobs', { action: 'review.followup', args: { review_anchor: { ...(anchor as object), seat: 'seat-9' }, question: recorded } }).catch((e: unknown) => e);
    expect((elsewhere as ApiError).code).toBe('invalid_request');
    const { job_id } = await t.post<{ job_id: string }>('/jobs', { action: 'review.followup', args: { review_anchor: anchor, question: recorded } });
    let job = await t.get<Job>(`/jobs/${job_id}`);
    for (let i = 0; i < 5; i++) job = await t.get<Job>(`/jobs/${job_id}`);
    expect(job).toMatchObject({ state: 'finished', exit_code: 0 });
    // A job does not move the replay: the findings are those of the position, which hold that answer.
    expect(seat1(await t.get<Findings>(`/reviews/${ROUND}/findings`)).activity.map((a) => a.kind)).toEqual(['decision', 'answer']);
  });

  it('keeps an environment check with its provider, and gives a job cancelled here nothing of the recorded result', async () => {
    const t = new MockTransport('rework');
    const codex = await t.post<{ job_id: string }>('/jobs', { action: 'environment.refresh', args: { provider: 'codex' } });
    const claude = await t.post<{ job_id: string }>('/jobs', { action: 'environment.refresh', args: { provider: 'claude' } });
    expect(claude.job_id).not.toBe(codex.job_id);
    const none = await t.post('/jobs', { action: 'environment.refresh', args: { provider: 'gemini' } }).catch((e: unknown) => e);
    expect((none as ApiError).code).toBe('invalid_request');
    const { job_id } = await t.post<{ job_id: string }>('/jobs', { action: 'integration.rework', args: {} });
    await t.get<Job>(`/jobs/${job_id}`);
    await t.get<Job>(`/jobs/${job_id}`);
    await t.post(`/jobs/${job_id}/cancel`, {});
    let job = await t.get<Job>(`/jobs/${job_id}`);
    for (let i = 0; i < 4; i++) job = await t.get<Job>(`/jobs/${job_id}`);
    expect(job).toMatchObject({ state: 'finished', exit_code: 130, error_kind: 'cancelled', result: null, resources: [] });
  });

  it('starts at the end of the recording by default and stays there', async () => {
    const t = new MockTransport('rework');
    expect(seat1(await t.get<Findings>(`/reviews/${ROUND}/findings`)).activity.map((a) => a.kind)).toEqual(['decision', 'answer', 'linked_plan']);
    expect((await t.get<{ eligible: boolean }>(`/integrations/${PARENT}/rework-eligibility`)).eligible).toBe(false);
    expect(t.demoScenario).toBe('rework');
    // An `at` that is not a positive number is the whole recording too.
    for (const at of [0, Number.NaN, -3]) {
      expect(seat1(await new MockTransport('rework', at).get<Findings>(`/reviews/${ROUND}/findings`)).activity).toHaveLength(3);
    }
  });
});


const STAGE = '/resources/stage/stage-100001b0000000000000000000000000';

for (const scenario of ['accept', 'rework', 'dual-partial']) {
  it.skipIf(!scenarios().includes(scenario))('retires only the pre-integration stage once the job finishes in ' + scenario, async () => {
    const before = await new MockTransport(scenario, 42).get(STAGE);
    expect(before).toMatchObject({ data: { can_integrate: true, integration: null } });
    await expect(new MockTransport(scenario, 43).get(STAGE)).resolves.toEqual(before);
    const done = new MockTransport(scenario, 44);
    await expect(done.get('/resources/stage/stage-100000e0000000000000000000000000')).resolves.toMatchObject({ data: { mode: 'direct' } });
    await expect(done.get(STAGE)).rejects.toBeInstanceOf(UnrecordedRead);
    const later = new MockTransport(scenario, scenario === 'accept' ? 61 : undefined);
    await expect(later.get(STAGE)).rejects.toBeInstanceOf(UnrecordedRead);
  });
}

it.skipIf(!have)('resumes at the next recorded stage read after integration', async () => {
  await expect(new MockTransport('accept', 62).get(STAGE)).resolves.toMatchObject({ data: { integration: { integration_id: PARENT } } });
});

it.skipIf(!scenarios().includes('dual-partial')).each([53, 54])('withholds the old review until the new details are recorded, step %d', async (at) => {
  const path = '/resources/review/' + ROUND;
  const before = await new MockTransport('dual-partial', 52).get(path);
  expect(before).toMatchObject({ data: { seats: [{ current_attempt: 1 }, { current_attempt: 1 }] } });
  const replay = new MockTransport('dual-partial', at);
  for (const query of [undefined, { history: 1 }, { session_logs: 1 }, { history: 1, session_logs: 1 }]) {
    await expect(replay.get(path, query)).rejects.toBeInstanceOf(UnrecordedRead);
  }
  expect(replay.demoPosition).toBe(at);
});

it.skipIf(!scenarios().includes('cancel'))('keeps the recorded lock answer across legal page sizes at the same offset', async () => {
  const before = new MockTransport('cancel', 45);
  const record = await before.get<Resource<unknown>>('/resources/task-test/' + TASK, { implementation_attempt: 1, test_attempt: 1 });
  const path = '/artifacts/' + record.artifacts.find((a) => a.stream === 'stdout')!.artifact_id;
  await expect(before.get(path, { offset: 0, limit: 8192 })).resolves.toMatchObject({ byte_count: 33, text: 'Offline build wrote artifact.bin\n' });
  await expect(before.get(path, { offset: 0, limit: 32 })).rejects.toBeInstanceOf(UnrecordedRead);
  const held = new MockTransport('cancel', 46);
  await expect(held.get(STAGE)).resolves.toMatchObject({ lock_busy: true, data: null });
  const busy = await held.get(path, { offset: 0, limit: 4096 });
  expect(busy).toMatchObject({ lock_busy: true, offset: 0, text: null, byte_count: null });
  for (const query of [{ offset: 1 }, { limit: 0 }, { limit: 65537 }, { limit: 1.5 }, { other: 1 }]) {
    await expect(held.get(path, query)).rejects.toBeInstanceOf(UnrecordedRead);
  }
  for (const limit of [1, 8192, 65536, undefined]) await expect(held.get(path, { limit })).resolves.toEqual(busy);
  await expect(held.get(path, { offset: 0, limit: 8192 })).resolves.toEqual(busy);
});
