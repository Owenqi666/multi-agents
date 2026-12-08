import { fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { expect, it, vi } from 'vitest';
import { setTransport } from '../api/client';
import { jobs } from '../api/jobs';
import type { Query } from '../api/transport';
import type { WholeTaskOwner } from '../api/types';
import { GoalPage } from '../pages/ProjectPages';
import { WholeTaskOwnerPanel } from '../pages/WholeTaskOwnerPanel';
import { fakeTransport } from './fake';

const author = { provider: 'codex', model: 'gpt-6.2-sol', effort: 'high' };
const independent = { provider: 'claude', model: 'claude-opus-5-5', effort: 'max' };
const models = [
  { family: 'Sol', model: author.model, provider: 'codex', efforts: ['high', 'ultra'] },
  { family: 'Opus', model: independent.model, provider: 'claude', efforts: ['high', 'max'] },
];
const goalId = 'goal-owner';
const candidate = 'b'.repeat(40);
const old = 'a'.repeat(40);
const record: WholeTaskOwner = {
  goal_id: goalId, status: 'candidate_ready', implementation: author, candidate, attempts: [], review: null,
};

async function show(owner: WholeTaskOwner) {
  const post = vi.fn(() => ({ job_id: 'owner-job', state: 'queued' }));
  setTransport(fakeTransport({
    '/jobs': { items: [] },
    '/jobs/owner-job': { job_id: 'owner-job', state: 'finished', exit_code: 0, result: {} },
    '/workspace': { read_only: false, presets: { roles: ['implementation', 'review'].map((id) => ({ id, candidates: models })) } },
    [`/resources/goal/${goalId}`]: (query: Query | undefined) => ({
      data: { goal_id: goalId, project_id: 'project-1', confirmed_goal: 'Implement the original goal', owner: query?.owner === '1' ? owner : null },
      artifacts: [],
    }),
  }, { '/jobs': post }));
  await jobs.init();
  render(<GoalPage id={goalId} />);
  await screen.findByRole('heading', { name: '整题工作区' });
  return post;
}

it('starts from a confirmed goal before a plan exists', async () => {
  const post = await show({ ...record, candidate: null, implementation: null, status: 'not_started' });
  const start = screen.getByRole('button', { name: '开始整题实施' }) as HTMLButtonElement;
  await waitFor(() => expect(start.disabled).toBe(false));
  fireEvent.click(start);
  await waitFor(() => expect(post).toHaveBeenCalledWith({
    action: 'project.owner.run', args: { goal_id: goalId, implementation: author },
  }));
  await jobs.waitFor('owner-job');
});

it('shows an unsigned candidate, drops stale evidence and routes revision back to the owner', async () => {
  const post = await show({ ...record, review: { candidate: old, seat: independent, outcome: 'approved', summary: 'old decision', findings: [] },
    public_evidence: { candidate: old, text: 'old tests' } });
  expect(screen.getByText(candidate)).toBeTruthy();
  expect(screen.getByText('尚未独审')).toBeTruthy();
  expect(screen.queryByText('old tests')).toBeNull();
  expect(screen.queryByText('old decision')).toBeNull();
  const picker = screen.getByRole('combobox', { name: '独立审核：模型' });
  expect(within(picker).queryByRole('option', { name: /Sol/ })).toBeNull();
  fireEvent.change(screen.getByLabelText('给负责人的补充说明'), { target: { value: 'Cover the boundary case' } });
  const revise = screen.getByRole('button', { name: '继续整题实施' }) as HTMLButtonElement;
  await waitFor(() => expect(revise.disabled).toBe(false));
  fireEvent.click(revise);
  await waitFor(() => expect(post).toHaveBeenCalledWith({
    action: 'project.owner.run', args: { goal_id: goalId, candidate, feedback: 'Cover the boundary case' },
  }));
  await jobs.waitFor('owner-job');
});

it('submits the whole workflow with the selected reviewer, live checkpoint and wall-clock budget', async () => {
  const post = await show({ ...record, checkpoint_candidate: old });
  const run = screen.getByRole('button', { name: '运行整题工作流' }) as HTMLButtonElement;
  fireEvent.change(screen.getByLabelText('整题限时（分钟）'), { target: { value: '60' } });
  await waitFor(() => expect(run.disabled).toBe(false));
  fireEvent.click(run);
  await waitFor(() => expect(post).toHaveBeenCalledWith({
    action: 'project.owner.work', args: { goal_id: goalId, candidate: old,
      seat: { ...independent, effort: 'high' }, timeout: 3600 },
  }));
  await jobs.waitFor('owner-job');
});

it('keeps typed feedback tied to the exact implementation checkpoint or review candidate', () => {
  setTransport(fakeTransport({ '/workspace': { presets: { roles: [] } } }));
  const panel = (owner: WholeTaskOwner) => <WholeTaskOwnerPanel goalId={goalId} owner={owner} />;
  const page = render(panel(record));
  const ownerInput = screen.getByLabelText('给负责人的补充说明') as HTMLTextAreaElement;
  const reviewInput = screen.getByLabelText('提交给审核者的实测记录（可选）') as HTMLTextAreaElement;
  const budget = screen.getByLabelText('整题限时（分钟）') as HTMLInputElement;
  fireEvent.change(ownerInput, { target: { value: 'Revise the first checkpoint' } });
  fireEvent.change(reviewInput, { target: { value: 'I tested the first candidate' } });
  fireEvent.change(budget, { target: { value: '25' } });
  page.rerender(panel({ ...record, checkpoint_candidate: old }));
  expect(ownerInput.value).toBe('');
  expect(reviewInput.value).toBe('I tested the first candidate');
  page.rerender(panel({ ...record, candidate: old, checkpoint_candidate: old }));
  expect(reviewInput.value).toBe('');
  expect(budget.value).toBe('25');
});
