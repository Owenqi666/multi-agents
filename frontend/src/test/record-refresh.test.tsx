import { act, fireEvent, render, renderHook, screen, waitFor } from '@testing-library/react';
import { afterEach, expect, it, vi } from 'vitest';
import { setTransport } from '../api/client';
import { jobs } from '../api/jobs';
import { recall, remember, useRead, useReadsInFlight } from '../api/reads';
import { ApiError, type Query } from '../api/transport';
import { WorkspaceProvider, useWorkspace } from '../api/workspace';
import { ActionButton } from '../components/Action';
import { ReadFrame } from '../components/ReadNote';
import { jobs as jobSamples } from '../fixtures/specimen';
import { setLangForTest } from '../i18n';
import { useAttention } from '../pages/Attention';
import { fakeTransport } from './fake';

function pending<T>() {
  let release!: (value: T) => void;
  const promise = new Promise<T>((resolve) => { release = resolve; });
  return { promise, release };
}

afterEach(() => vi.useRealTimers());

it('only exposes the current key, even on the first render and with a pending old request', async () => {
  const old = pending<string>();
  const next = pending<string>();
  remember('first', 'private draft');
  const renders: Array<[string | null, string | null]> = [];
  const view = renderHook((key: string | null) => {
    const read = useRead(key, () => key === 'first' ? old.promise : next.promise, { locking: false });
    renders.push([key, read.data]);
    return { data: read.data, outstanding: useReadsInFlight() };
  }, { initialProps: 'first' as string | null });
  expect(view.result.current.data).toBe('private draft');
  view.rerender('next');
  expect(renders.filter(([key]) => key === 'next').every(([, value]) => value === null)).toBe(true);
  await act(async () => next.release('correct'));
  expect(view.result.current).toEqual({ data: 'correct', outstanding: 0 });
  await act(async () => old.release('late'));
  expect(view.result.current).toEqual({ data: 'correct', outstanding: 0 });
  view.rerender(null);
  expect(view.result.current.data).toBeNull();
  view.rerender('next');
  expect(view.result.current.data).toBe('correct');
  await act(async () => {});
});

it('keeps the newer poll on screen and in the cache when two polls finish in reverse order', async () => {
  vi.useFakeTimers();
  const running = { job_id: 'job', state: 'running', action: 'project.owner.work' };
  setTransport(fakeTransport({ '/jobs': { items: [running] }, '/jobs/job': running }));
  await jobs.init();
  const slow = pending<string>();
  const fetch = vi.fn().mockResolvedValueOnce('first').mockReturnValueOnce(slow.promise).mockResolvedValue('third');
  const hook = renderHook(() => useRead<string>('goal', fetch, { locking: false, pollWhileJob: true }));
  await act(() => vi.advanceTimersByTimeAsync(10000));
  expect(fetch).toHaveBeenCalledTimes(3);
  expect(hook.result.current.data).toBe('third');
  await act(async () => slow.release('second'));
  expect(hook.result.current.data).toBe('third');
  expect(recall('goal')?.data).toBe('third');
});

it.each(['older first', 'newer first'])('keeps the accepted inbox reading across overlapping polls (%s)', async (order) => {
  vi.useFakeTimers();
  const running = { job_id: 'job', state: 'running', action: 'project.owner.work' };
  const row = (id: string) => ({ kind: 'project-plan', id: 'p', label: id, reason: 'choose_stage', detail: id, href: '/plans/p?stage=' + id });
  const slow = pending<unknown>();
  const newer = pending<unknown>();
  const replies = [
    { complete: false, items: [row('initial')] },
    slow.promise, newer.promise,
    { complete: false, items: [] },
  ];
  const fake = fakeTransport({ '/jobs': { items: [running] }, '/jobs/job': running });
  setTransport({
    post: fake.post,
    async get<T>(path: string, query?: Query) {
      return path === '/attention' ? await replies.shift() as T : fake.get<T>(path, query);
    },
  });
  await jobs.init();
  const view = renderHook(() => useAttention());
  const rows = () => view.result.current.rows.map(({ href, pending }) => [href, pending]);
  await act(() => vi.advanceTimersByTimeAsync(0));
  expect(rows()).toEqual([['/plans/p?stage=initial', false]]);
  await act(() => vi.advanceTimersByTimeAsync(5000));
  expect.soft(rows()).toEqual([['/plans/p?stage=initial', true]]);
  await act(() => vi.advanceTimersByTimeAsync(5000));
  const earlier = () => act(async () => slow.release({ complete: true, items: [row('old')] }));
  if (order === 'older first') {
    await earlier();
    expect.soft(rows()).toEqual([['/plans/p?stage=old', true]]);
  }
  await act(async () => newer.release({ complete: true, items: [row('new')] }));
  expect(rows()).toEqual([['/plans/p?stage=new', false]]);
  if (order === 'newer first') await earlier();
  expect(rows()).toEqual([['/plans/p?stage=new', false]]);
  await act(() => vi.advanceTimersByTimeAsync(5000));
  expect(replies).toHaveLength(0);
  expect(view.result.current.partial).toBe(true);
  expect(rows()).toEqual([['/plans/p?stage=new', true]]);
});

it('never replaces another reader’s newer cached result with an older response', async () => {
  const earlier = pending<string>();
  const first = renderHook(() => useRead('shared', () => earlier.promise, { locking: false }));
  renderHook(() => useRead('shared', async () => 'new', { locking: false }));
  await waitFor(() => expect(recall('shared')?.data).toBe('new'));
  await act(async () => earlier.release('old'));
  expect(first.result.current.data).toBe('new');
  expect(first.result.current.loading).toBe(false);
  expect(recall('shared')?.data).toBe('new');
});

const button = (label: string) => screen.getByRole<HTMLButtonElement>('button', { name: label });
const action = (label: string) => <ActionButton action="integration.accept" label={label} args={() => ({})} />;

it.each(['network', 'lock'])('holds only dependent actions across nested reads until a successful retry (%s)', async (kind) => {
  const transport = fakeTransport({ '/jobs': { items: [] } });
  setTransport(transport);
  await jobs.init();
  remember('round', 'cached');
  let recovered = false;
  function Page() {
    const outer = useRead('round', async () => {
      if (recovered) return 'fresh';
      if (kind === 'lock') return { lock_busy: true };
      throw new ApiError(0, 'network', 'offline');
    }, { locking: true });
    const inner = useRead('details', async () => 'detail', { locking: false });
    return <>
      <ReadFrame read={outer} what="审核">
        {(value) => <><span>{String(value)}</span><ReadFrame read={inner} what="详情">{() => action('protected')}</ReadFrame></>}
      </ReadFrame>
      {action('independent')}
    </>;
  }
  render(<Page />);
  await waitFor(() => expect(button('independent').disabled).toBe(false));
  expect(screen.getByText('cached')).toBeTruthy();
  expect(button('protected').disabled).toBe(true);
  fireEvent.click(button('protected'));
  expect(transport.calls.some((call) => call.startsWith('POST'))).toBe(false);
  if (kind === 'network') {
    expect(screen.getByText(/连不上本机服务/)).toBeTruthy();
    expect(screen.queryByText(/作业运行中/)).toBeNull();
  } else {
    expect(screen.getByText(/^上次读取时仓库正忙。下面是 \d{2}:\d{2}:\d{2} 读到的审核。$/)).toBeTruthy();
    expect(screen.queryByText(/作业运行中|自动读取/)).toBeNull();
  }
  recovered = true;
  fireEvent.click(button('重新读取'));
  await screen.findByText('fresh');
  await waitFor(() => expect(button('protected').disabled).toBe(false));
});

it('does not submit with a cached writable workspace after losing its connection', async () => {
  const writable = { read_only: false, repository: '/repo' };
  let lost = true;
  setTransport(fakeTransport({
    '/jobs': { items: [] }, '/workspace': () => lost ? new ApiError(0, 'network', 'lost') : writable,
  }));
  await jobs.init();
  remember('workspace', writable);
  function Page() {
    const ws = useWorkspace();
    return <><span>{ws.error ? 'offline' : 'online'}</span><button onClick={ws.reload}>check</button>{action('save')}</>;
  }
  render(<WorkspaceProvider><Page /></WorkspaceProvider>);
  await screen.findByText('offline');
  expect(button('save').disabled).toBe(true);
  lost = false;
  fireEvent.click(button('check'));
  await waitFor(() => expect(button('save').disabled).toBe(false));
});

for (const lang of ['zh', 'en'] as const) {
  it.each([true, false])('offers a manual retry for a busy reply without a tracked job (' + lang + ', cache %s)', async (cached) => {
    setLangForTest(lang);
    const transport = fakeTransport({ '/jobs': { items: [] } });
    setTransport(transport);
    await jobs.init();
    if (cached) remember('external', 'previous');
    let count = 0;
    function Page() {
      const read = useRead('external', async () => ++count === 1 ? { lock_busy: true } : 'current', { locking: true });
      return <ReadFrame read={read} what={lang === 'en' ? 'Review' : '审核'}>
        {(value) => <><span>{String(value)}</span>{action('accept')}</>}
      </ReadFrame>;
    }
    const view = render(<Page />);
    const retry = await screen.findByRole<HTMLButtonElement>('button', { name: lang === 'en' ? 'Read again' : '重新读取' });
    expect(count).toBe(1);
    expect(retry.disabled).toBe(false);
    const text = view.container.textContent;
    expect(text).toContain(lang === 'en' ? 'The repository was busy' : '上次读取时仓库正忙');
    expect(text).not.toMatch(/作业运行中|作业结束后自动读取|running job|job is running|automatically/i);
    if (cached) {
      expect(text).toMatch(/\d{2}:\d{2}:\d{2}/);
      expect(screen.getByText('previous')).toBeTruthy();
      expect(button('accept').disabled).toBe(true);
    } else {
      expect(screen.queryByText('previous')).toBeNull();
      expect(screen.queryByRole('button', { name: 'accept' })).toBeNull();
    }
    fireEvent.click(retry);
    expect(await screen.findByText('current')).toBeTruthy();
    expect(button('accept').disabled).toBe(false);
    expect(count).toBe(2);
    expect(transport.calls).toEqual(['GET /jobs']);
  });

  it('waits for a tracked job before the first read (' + lang + ')', async () => {
    setLangForTest(lang);
    const running = jobSamples.find((j) => j.label === 'running')!.job;
    setTransport(fakeTransport({ '/jobs': { items: [running] }, ['/jobs/' + running.job_id]: running }));
    await jobs.init();
    const fetch = vi.fn(async () => 'current');
    function Page() {
      const read = useRead('in-progress', fetch, { locking: true });
      return <ReadFrame read={read} what={lang === 'en' ? 'Review' : '审核'}>
        {(value) => <span>{value}</span>}
      </ReadFrame>;
    }
    render(<Page />);
    expect(await screen.findByText(lang === 'en' ? 'Readable after the running job ends' : '作业运行中，结束后可读')).toBeTruthy();
    expect(screen.getByText(lang === 'en' ? /automatically when the job ends/ : /作业结束后自动读取/)).toBeTruthy();
    expect(screen.queryByRole('button', { name: lang === 'en' ? 'Read again' : '重新读取' })).toBeNull();
    expect(fetch).not.toHaveBeenCalled();
  });
}
