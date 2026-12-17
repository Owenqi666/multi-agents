import { fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { afterEach, expect, it, vi } from 'vitest';
import { setTransport } from '../api/client';
import { jobs } from '../api/jobs';
import { ApiError } from '../api/transport';
import { App } from '../app/App';
import { MockTransport, scenarios } from '../mock/transport';
import { fakeTransport } from './fake';

afterEach(() => {
  vi.restoreAllMocks();
  window.history.replaceState(null, '', '/');
  localStorage.clear();
});

const changeLanguage = (name: string) => fireEvent.click(screen.getByRole('radio', { name }));
async function submit(name: string | RegExp) {
  const button = await screen.findByRole<HTMLButtonElement>('button', { name });
  await waitFor(() => expect(button.disabled).toBe(false));
  fireEvent.click(button);
  return within(button.closest('.action') as HTMLElement).findByRole('alert');
}

it.skipIf(!scenarios().includes('dual-partial'))('translates the same refused replay without submitting another retry', async () => {
  const replay = new MockTransport('dual-partial', 49);
  const post = vi.spyOn(replay, 'post');
  setTransport(replay);
  window.history.replaceState(null, '', '/jobs/10000350000000000000000000000000?mock=dual-partial&at=49');
  render(<App />);
  const alert = await submit(/只补跑缺失的席位/);
  const original = alert.textContent;
  expect(original).toMatch(/请求不对.*这是演示。.*integration.retry_review/);
  changeLanguage('English');
  expect(alert.textContent).toBe('The service rejected the request. This is a demonstration. At this step of the replay the recording does not yet hold a submission of “integration.retry_review”.');
  changeLanguage('中文');
  expect(alert.isConnected).toBe(true);
  expect(alert.textContent).toBe(original);
  expect(post).toHaveBeenCalledTimes(1);
  expect(jobs.idle).toBe(true);
  expect(jobs.getState().recent).toEqual([]);
});

it.each([
  ['invalid_request', 'The service rejected the request.', '', ''],
  ['job_unavailable', 'This action is not available now.', '', ''],
  ['busy', 'A job is already running', 'View that job', '/jobs/job%2F1'],
  ['confirmation_unknown', 'No submission receipt was received.', 'Recent jobs', '/jobs'],
])('keeps the draft, service detail and links when switching after %s', async (code, message, link, href) => {
  const detail = '这是演示。 server detail {0}';
  const service = fakeTransport({
    '/workspace': { repository: '/test', read_only: false, head: 'abc', presets: { roles: [] } },
    '/jobs': { items: [] }, '/runs': { items: [] },
  }, { '/jobs': new ApiError(code === 'confirmation_unknown' ? 0 : 409, code, detail, { active_job_id: 'job/1' }) });
  setTransport(service);
  vi.spyOn(window, 'confirm').mockReturnValue(true);
  window.history.replaceState(null, '', '/new');
  render(<App />);
  const input = await screen.findByLabelText<HTMLTextAreaElement>('原始目标');
  fireEvent.change(input, { target: { value: 'keep this goal' } });
  const alert = await submit('直接确认为目标');
  const original = alert.textContent;
  const calls = [...service.calls];
  changeLanguage('English');
  expect(alert.textContent).toContain(message);
  if (link) expect(within(alert).getByRole('link', { name: link }).getAttribute('href')).toBe(href);
  else expect(alert.textContent).toBe(message + ' ' + detail);
  expect(screen.getByLabelText('Original goal')).toBe(input);
  changeLanguage('中文');
  expect(screen.getByLabelText('原始目标')).toBe(input);
  expect(input.value).toBe('keep this goal');
  expect(alert.isConnected).toBe(true);
  expect(alert.textContent).toBe(original);
  expect(service.calls).toEqual(calls);
  expect(calls.filter((call) => call.startsWith('POST'))).toEqual(['POST /jobs project.confirm']);
});

it.skipIf(!scenarios().includes('rework')).each(['replay', 'service'])('keeps the decision and translates only the interface after a %s refusal', async (source) => {
  const replay = new MockTransport('rework', 56);
  const post = vi.spyOn(replay, 'post');
  const detail = '这是演示。 seat-1 原始信息 {0}';
  if (source === 'service') post.mockRejectedValueOnce(new ApiError(400, 'invalid_request', detail));
  setTransport(replay);
  const path = '/reviews/10000360000000000000000000000000?mock=rework&at=56';
  window.history.replaceState(null, '', path);
  render(<App />);
  const reason = await screen.findByLabelText<HTMLTextAreaElement>('判断的理由');
  fireEvent.click(screen.getByText('记录你的判断'));
  fireEvent.click(screen.getByRole('radio', { name: '存疑' }));
  fireEvent.change(reason, { target: { value: 'Keep my draft.' } });
  fireEvent.click(screen.getByRole('button', { name: '记录判断' }));
  const alert = await screen.findByRole('alert');
  const original = alert.textContent;
  expect(original).toContain(source === 'service' ? detail : '选「确认存在」，理由填「The candidate still shows draft.」');
  changeLanguage('English');
  expect(alert.textContent).toBe('The service rejected the request. ' + (source === 'service' ? detail :
    'This is a demonstration. Only the recorded judgement can be replayed: choose “Confirmed” and enter the reason “The candidate still shows draft.”. No other judgement is recorded.'));
  expect(screen.getByRole('radio', { name: 'Disputed' }).getAttribute('aria-checked')).toBe('true');
  expect(screen.getByLabelText('Reason for the decision')).toBe(reason);
  changeLanguage('中文');
  expect(alert.isConnected).toBe(true);
  expect(alert.textContent).toBe(original);
  expect(reason.value).toBe('Keep my draft.');
  expect(post).toHaveBeenCalledTimes(1);
  expect(window.location.pathname + window.location.search).toBe(path);
});
