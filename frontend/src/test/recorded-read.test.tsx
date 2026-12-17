import { fireEvent, render, screen } from '@testing-library/react';
import { afterEach, expect, it } from 'vitest';
import { setTransport } from '../api/client';
import { ApiError } from '../api/transport';
import { App } from '../app/App';
import { MockTransport, scenarios } from '../mock/transport';
import { fakeTransport } from './fake';

afterEach(() => window.history.replaceState(null, '', '/'));

function openSample(path: string) {
  window.history.replaceState(null, '', path + '?mock=cancel&at=49');
  setTransport(new MockTransport('cancel', 49));
  render(<App />);
}

const sample = it.skipIf(!scenarios().includes('cancel'));

it.skipIf(!scenarios().includes('accept'))('shows a setup gap for an unrecorded baseline and restores the check on return to HEAD', async () => {
  window.history.replaceState(null, '', '/new?mock=accept');
  setTransport(new MockTransport('accept'));
  render(<App />);
  expect(await screen.findByText('已登记测试命令')).toBeTruthy();
  const input = screen.getByLabelText('基线提交') as HTMLInputElement;
  const head = input.value;
  fireEvent.change(input, { target: { value: '200000b000000000000000000000000000000000' } });
  expect(await screen.findByText('这段回放没有录制检查接入。', {}, { timeout: 3000 })).toBeTruthy();
  expect(screen.queryByText('已登记测试命令')).toBeNull();
  expect(screen.queryByText(head)).toBeNull();
  fireEvent.click(screen.getByRole('radio', { name: 'English' }));
  expect(screen.getByText('This part of the recording does not include the setup check.')).toBeTruthy();
  expect.soft(screen.queryByText(/Checked against the baseline selected above/)).toBeNull();
  expect.soft(screen.queryByRole('button', { name: 'Check this baseline again' })).toBeNull();
  fireEvent.change(input, { target: { value: head } });
  expect(await screen.findByText('Test commands registered', {}, { timeout: 3000 })).toBeTruthy();
  expect(screen.getByText(head)).toBeTruthy();
  expect(screen.getByText(/Checked against the baseline selected above/)).toBeTruthy();
});

sample('labels sample timestamps without changing the recorded outcome', async () => {
  openSample('/jobs/100002a0000000000000000000000000');
  expect(await screen.findByText('已取消')).toBeTruthy();
  expect(screen.getByText('130')).toBeTruthy();
  expect(screen.getByRole('note').textContent).toContain('时间仅为示例，无法据此判断事件顺序或耗时');
  fireEvent.click(screen.getByRole('radio', { name: 'English' }));
  expect(screen.getByRole('note').textContent).toMatch(/^Demonstration:/);
  expect(screen.getByRole('note').textContent).toContain('Sample times do not show the actual order or duration of events');
});

sample.each([
  ['/projects', '项目列表', 'project list'],
  ['/task-plans', '规划历史', 'planning history'],
  ['/reviews', '审核历史', 'review history'],
  ['/jobs/100002f0000000000000000000000000', '作业详情', 'job details'],
])('identifies an unrecorded read at this step on %s and links to the same full sample', async (path, zh, en) => {
  openSample(path);
  expect(await screen.findByText('这段回放没有录制' + zh + '。')).toBeTruthy();
  if (path === '/reviews') expect(await screen.findByText('这段回放没有录制快照历史。')).toBeTruthy();
  expect(screen.queryByText('找不到这条记录。')).toBeNull();
  expect(screen.queryByText('重新读取')).toBeNull();
  expect(screen.getByRole('link', { name: '打开完整样例' }).getAttribute('href')).toBe('/?mock=cancel');
  fireEvent.click(screen.getByRole('radio', { name: 'English' }));
  expect(screen.getByText('This part of the recording does not include the ' + en + '.')).toBeTruthy();
  expect(screen.getByRole('link', { name: 'Open the full sample' }).getAttribute('href')).toBe('/?mock=cancel');
});

it.each([
  [new ApiError(404, 'not_found', '模拟样例里没有这次读取。'), '找不到这条记录。'],
  [new ApiError(0, 'network', 'offline'), '连不上本机服务，确认它还在运行。'],
  [new ApiError(404, 'archive_unsupported', 'older archive'), '此归档版本不支持这个记录类型。 older archive'],
] as const)('preserves a service error even with replay query parameters (%s)', async (error, text) => {
  window.history.replaceState(null, '', '/projects?mock=cancel&at=49');
  setTransport(fakeTransport({ '/workspace': {}, '/jobs': { items: [] }, '/runs': error }));
  render(<App />);
  expect(await screen.findByText(text)).toBeTruthy();
  expect(screen.getByRole('button', { name: '重新读取' })).toBeTruthy();
  expect(screen.queryByRole('note')).toBeNull();
  expect(screen.queryByText(/这段回放|打开完整样例/)).toBeNull();
});

it('keeps an actual not_found answer in a recording distinct from a missing exchange', async () => {
  window.history.replaceState(null, '', '/projects?mock=cancel');
  const error = new ApiError(404, 'not_found', '模拟样例里没有这次读取。');
  setTransport(Object.assign(fakeTransport({ '/workspace': {}, '/jobs': { items: [] }, '/runs': error }), { demoScenario: 'cancel' }));
  render(<App />);
  expect(await screen.findByText('找不到这条记录。')).toBeTruthy();
  expect(screen.queryByText(/这段回放没有录制/)).toBeNull();
});

it('does not switch to recorded steps for a recorded error response on the home page', async () => {
  const error = new ApiError(404, 'not_found', 'No matching records');
  const t = fakeTransport({ '/workspace': {}, '/jobs': { items: [] }, '/attention': { items: [], complete: true }, '/runs': error });
  setTransport(Object.assign(t, { demoScenario: 'cancel', recordedSteps: async () => ({ steps: [], partial: false }) }));
  render(<App />);
  expect(await screen.findByText(/刷新最近的记录失败/)).toBeTruthy();
  expect(screen.queryByText('录制片段')).toBeNull();
});

it.skipIf(!scenarios().includes('rework')).each(['/', '/stages/stage-100001b0000000000000000000000000'])(
  'marks an outdated stage instead of offering another merge at %s', async (path) => {
    window.history.replaceState(null, '', path + '?mock=rework');
    setTransport(new MockTransport('rework'));
    render(<App />);
    expect(await screen.findByText(/第 42 步的阶段详情在第 44 步已过时/)).toBeTruthy();
    expect(screen.queryByText(/可以合并子卡/)).toBeNull();
    expect(screen.queryByRole('button', { name: '合并子卡' })).toBeNull();
    if (path === '/') {
      // The inbox loads independently of the stage details.
      expect(await screen.findByText('阶段审核已通过，创建集成')).toBeTruthy();
      expect(screen.queryByText(/可以合并子卡/)).toBeNull();
      expect(screen.queryByRole('button', { name: '合并子卡' })).toBeNull();
    }
  },
);

it.skipIf(!scenarios().includes('dual-partial'))('explains the review gap on the recorded after-retry link in either language', async () => {
  window.history.replaceState(null, '', '/reviews/10000360000000000000000000000000?mock=dual-partial&at=54');
  setTransport(new MockTransport('dual-partial', 54));
  render(<App />);
  expect(await screen.findByText('第 51 步的审核轮详情在第 53 步已过时。当前回放位置没有更新后的详情。')).toBeTruthy();
  expect(screen.queryByText('失败')).toBeNull();
  expect(screen.queryByText('actual-claude')).toBeNull();
  fireEvent.click(screen.getByRole('radio', { name: 'English' }));
  expect(screen.getByText('Review round details from step 51 were out of date by step 53. Updated details are unavailable at this point in the recording.')).toBeTruthy();
  expect(window.location.search).toBe('?mock=dual-partial&at=54');
});
