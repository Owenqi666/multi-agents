import { fireEvent, render, screen } from '@testing-library/react';
import { afterEach, expect, it, vi } from 'vitest';
import { setTransport } from '../api/client';
import { ApiError } from '../api/transport';
import { App } from '../app/App';
import { setLangForTest } from '../i18n';
import { MockTransport } from '../mock/transport';
import { ReviewSessionLogs } from '../pages/SessionLogs';
import { fakeTransport } from './fake';

afterEach(() => {
  vi.restoreAllMocks();
  window.history.replaceState(null, '', '/');
  localStorage.clear();
});

const switchTo = (name: string) => fireEvent.click(screen.getByRole('radio', { name }));
const titles = () => [screen.getByRole('heading', { level: 1 }).textContent, document.querySelector('figcaption .log-title')?.textContent];

it('translates the open command log and its caption without fetching the log again', async () => {
  const replay = new MockTransport('cancel', 45);
  const get = vi.spyOn(replay, 'get');
  const post = vi.spyOn(replay, 'post');
  vi.spyOn(window, 'scrollTo').mockImplementation(() => {});
  setTransport(replay);
  window.history.replaceState(null, '', '/stages/stage-100000e0000000000000000000000000?mock=cancel&at=45');
  render(<App />);
  fireEvent.click(await screen.findByRole('button', { name: '日志' }));
  fireEvent.click(await screen.findByRole('link', { name: '命令 1 stdout' }));
  const body = await screen.findByText('Offline build wrote artifact.bin');
  const reads = get.mock.calls.length;
  const url = new URL(window.location.href);
  expect(Object.fromEntries(url.searchParams)).toMatchObject({ locking: '1', mock: 'cancel', at: '45' });
  expect(titles()).toEqual(['命令 1 stdout', '命令 1 stdout']);
  switchTo('English');
  expect(screen.getByText('Bytes 0–33 of 33')).toBeTruthy();
  expect.soft(titles()).toEqual(['Command 1 stdout', 'Command 1 stdout']);
  switchTo('中文');
  expect(titles()).toEqual(['命令 1 stdout', '命令 1 stdout']);
  expect(body.isConnected).toBe(true);
  expect(body.textContent).toBe('Offline build wrote artifact.bin\n');
  expect(window.location.href).toBe(url.href);
  expect(get).toHaveBeenCalledTimes(reads);
  expect(post).not.toHaveBeenCalled();
});

const raw = '日志 /李明/{0}?q=a+b&x=#';
async function openLog(href: string) {
  setTransport(fakeTransport({
    '/workspace': {}, '/jobs': { items: [] },
    '/artifacts/example': { text: raw, offset: 0, next_offset: null, stream: 'stdout' },
  }));
  window.history.replaceState(null, '', href);
  render(<App />);
  await screen.findByText(raw);
}

it('opens a copied review session link in the current language and keeps the seat name literal', async () => {
  const list = render(<ReviewSessionLogs round={{
    round_id: 'r', snapshot_id: 's', status: 'ready', metadata: { kind: 'review', created_at: '' }, assessment: null,
    seats: [{ key: raw, provider: 'test', requested_model: '', requested_effort: '', current_attempt: 2,
      attempts: [{ number: 2, status: 'succeeded', reported_model: null, reported_effort: null }] }],
  }} artifacts={[{ artifact_id: 'example', key: 'session-review-1', coordinates: { seat: 1, review_attempt: 2 } }]} />);
  const zh = `席位 ${raw} · 尝试 2 · 会话输出`;
  const en = `Seat ${raw} · attempt 2 · Session output`;
  const href = screen.getByRole<HTMLAnchorElement>('link', { name: zh }).href;
  list.unmount();
  setLangForTest('en');
  await openLog(href);
  expect.soft(titles()).toEqual([en, en]);
  switchTo('中文');
  expect(titles()).toEqual([zh, zh]);
  expect(document.querySelector('.log-body')?.textContent).toBe(raw);
});

it.each(['命令 1 stdout', '模型会话日志', '  ' + raw + '  '])('keeps an existing literal title unchanged (%s)', async (title) => {
  await openLog('/logs/example?' + new URLSearchParams({ title }));
  switchTo('English');
  expect(titles()).toEqual([title, title]);
  expect(document.querySelector('.log-body')?.textContent).toBe(raw);
});

it('translates the action in a job log link without locking or rereading the log', async () => {
  const job = { job_id: 'j', action: 'integration.review', state: 'finished', exit_code: 0,
    artifacts: [{ artifact_id: 'example', stream: 'stderr', byte_count: new TextEncoder().encode(raw).length }] };
  const transport = fakeTransport({
    '/workspace': {}, '/jobs': { items: [job] }, '/jobs/j': job, '/jobs/j/activity': { job_id: 'j' },
    '/artifacts/example': { text: raw, offset: 0, next_offset: null, stream: 'stderr' },
  });
  vi.spyOn(window, 'scrollTo').mockImplementation(() => {});
  setTransport(transport);
  window.history.replaceState(null, '', '/jobs/j');
  render(<App />);
  fireEvent.click(await screen.findByText('stderr', { selector: 'a' }));
  const body = await screen.findByText(raw);
  const url = new URL(window.location.href);
  const calls = [...transport.calls];
  expect(url.searchParams.has('locking')).toBe(false);
  expect(titles()).toEqual(['集成审核 stderr', '集成审核 stderr']);
  switchTo('English');
  expect.soft(titles()).toEqual(['Integration review stderr', 'Integration review stderr']);
  expect(body.isConnected).toBe(true);
  expect(body.textContent).toBe(raw);
  expect(window.location.href).toBe(url.href);
  expect(transport.calls).toEqual(calls);
});

it.each([
  ['workspace_unavailable', '服务读取工作区失败，可以重试。', 'The service could not read the workspace. You can retry.'],
  ['custom_error', raw, raw],
])('shows a next-page error in the current language and retries the same offset (%s)', async (code, zh, en) => {
  const pages = vi.fn()
    .mockReturnValueOnce({ offset: 0, next_offset: 3, text: 'abc' })
    .mockReturnValueOnce(new ApiError(503, code, raw))
    .mockReturnValueOnce({ offset: 3, next_offset: null, text: 'def' });
  setTransport(fakeTransport({ '/workspace': {}, '/jobs': { items: [] }, '/artifacts/example': pages }));
  window.history.replaceState(null, '', '/logs/example?locking=1');
  render(<App />);
  fireEvent.click(await screen.findByRole('button', { name: '读下一页' }));
  await screen.findByText(zh);
  switchTo('English');
  expect.soft(document.querySelector('.stale-note')?.textContent).toBe(en);
  expect(screen.getByText('abc')).toBeTruthy();
  expect(pages).toHaveBeenCalledTimes(2);
  fireEvent.click(screen.getByRole('button', { name: 'Read next page' }));
  await screen.findByText('abcdef');
  expect(document.querySelector('.stale-note')).toBeNull();
  expect(pages.mock.calls).toEqual([0, 3, 3].map((offset) => [{ offset, limit: 8192 }]));
});
