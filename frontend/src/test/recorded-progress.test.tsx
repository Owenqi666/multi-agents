import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, expect, it, vi } from 'vitest';
import { setTransport } from '../api/client';
import { App } from '../app/App';
import { MockTransport } from '../mock/transport';
import { fakeTransport } from './fake';

const task = '/tasks/10000100000000000000000000000000';
const direct = '/stages/stage-100000e0000000000000000000000000';
const project = '/projects/project-10000070000000000000000000000000';
const plan = '/plans/plan-100000a0000000000000000000000000';

afterEach(() => {
  vi.restoreAllMocks();
  window.history.replaceState(null, '', '/');
});

function open(path: string, at?: number, scenario = 'accept') {
  const replay = new MockTransport(scenario, at);
  const post = vi.spyOn(replay, 'post');
  vi.spyOn(window, 'scrollTo').mockImplementation(() => {});
  setTransport(replay);
  window.history.replaceState(null, '', path + '?mock=' + scenario + (at ? '&at=' + at : ''));
  render(<App />);
  return post;
}

it.each([
  [task, 22, '还没有测试。', '运行测试'], [task, 24, '还没有测试。', '运行测试'],
  [project, 15, '还没有计划。', '生成计划'], [project, 16, '还没有计划。', '生成计划'],
] as const)('keeps the original action on %s at step %d, even with a submission alone', async (path, at, text, action) => {
  open(path, at);
  await screen.findByText(text);
  await waitFor(() => expect(screen.getByRole<HTMLButtonElement>('button', { name: action }).disabled).toBe(false));
  expect(screen.queryByText(/已过时/)).toBeNull();
});

it.each([
  ['accept', 25], ['accept', 29], ['accept', 30], ['accept', undefined], ['rework', undefined], ['dual-partial', undefined],
] as const)('keeps the implementation report but retires the old test prompt in %s at %s', async (scenario, at) => {
  const post = open(at ? task : direct, at, scenario);
  if (!at) {
    await screen.findByRole('button', { name: '日志' });
    fireEvent.click(screen.getByRole('link', { name: '实施详情' }));
  }
  await screen.findByText(/Delivered backend\/amount.py in the offline fixture/);
  expect(window.location.pathname).toBe(task);
  expect.soft(screen.queryAllByText(/还没有测试。|还没有审核。|下一步：运行登记的测试命令。/)).toHaveLength(0);
  expect.soft(screen.queryByRole('button', { name: '运行测试' })).toBeNull();
  expect(screen.getByText(/第 22 步的实施记录已过时。第 25 步/)).toBeTruthy();
  fireEvent.click(screen.getByRole('radio', { name: 'English' }));
  expect(screen.getByText(/implementation record from step 22 is out of date.*step 25/i)).toBeTruthy();
  expect(screen.getByRole('link', { name: 'View job' }).getAttribute('href'))
    .toBe('/jobs/10000170000000000000000000000000' + window.location.search);
  expect(post).not.toHaveBeenCalled();
});

it.each([[project, 17], [project, 18], ['/projects', undefined], [plan, undefined]] as const)(
  'keeps the confirmed goal without offering a first plan from %s at %s', async (path, at) => {
    const post = open(path, at);
    if (path !== project) fireEvent.click(await screen.findByRole('link', { name: path === plan ? '打开项目' : /Build the amount/ }));
    await screen.findByText(/Use the checked output format/);
    expect(window.location.pathname).toBe(project);
    expect.soft(screen.queryByText('还没有计划。')).toBeNull();
    expect.soft(screen.queryByRole('button', { name: /生成.*计划/ })).toBeNull();
    expect(screen.getByText(/第 15 步的计划列表已过时。第 17 步/)).toBeTruthy();
    fireEvent.click(screen.getByRole('radio', { name: 'English' }));
    expect(screen.getByText(/plan list from step 15 is out of date.*step 17/i)).toBeTruthy();
    expect(screen.getByRole('link', { name: 'View job' }).getAttribute('href'))
      .toBe('/jobs/10000090000000000000000000000000' + window.location.search);
    expect(post).not.toHaveBeenCalled();
  },
);

it('keeps a later lock response on the task page', async () => {
  open(task, 43, 'cancel');
  await screen.findByText('上次读取时仓库正忙');
  expect(screen.queryByText(/已过时/)).toBeNull();
  expect(screen.queryByRole('button', { name: '运行测试' })).toBeNull();
});

it.each([[task, '/resources/task/' + task.split('/')[2], 22, '运行测试'],
  [project, '/resources/project/' + project.split('/')[2], 15, '生成计划']] as const)(
  'preserves the recorded JSON and keeps service reads independent of replay hints at %s', async (path, resource, at, action) => {
    const full = new MockTransport('accept');
    const record = await full.get(resource);
    expect(record).toEqual(await new MockTransport('accept', at).get(resource));
    setTransport(fakeTransport({ '/workspace': await full.get('/workspace'), '/jobs': { items: [] }, [resource]: record }));
    window.history.replaceState(null, '', path + '?mock=accept');
    render(<App />);
    await screen.findByRole('button', { name: action });
    expect(screen.queryByText(/已过时/)).toBeNull();
  },
);
