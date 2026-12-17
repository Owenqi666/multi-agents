import { fireEvent, render, screen } from '@testing-library/react';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { setTransport } from '../api/client';
import type { ReviewFindings } from '../api/types';
import { Link, navigate, replaceReplayPosition, replayPosition } from '../app/router';
import { MockTransport, scenarios } from '../mock/transport';

beforeEach(() => { vi.spyOn(window, 'scrollTo').mockImplementation(() => {}); });
afterEach(() => {
  window.history.replaceState(null, '', '/');
  vi.restoreAllMocks();
});

it('keeps the playing sample and step in both the copyable link and the next route', () => {
  setTransport(new MockTransport('rework', 67));
  window.history.replaceState(null, '', '/reviews/one?mock=rework&at=67&finding=stale');
  const target = '/integrations/child?rework_job=job%2Fone&tag=a&tag=b#review';
  const expected = '/integrations/child?rework_job=job%2Fone&tag=a&tag=b&mock=rework&at=67#review';
  render(<Link href={target}>Details</Link>);
  const link = screen.getByRole('link');
  expect(link.getAttribute('href')).toBe(expected);
  fireEvent.click(link);
  expect(window.location.pathname + window.location.search + window.location.hash).toBe(expected);
  navigate('/task-plans/next?reused=1', true);
  expect(window.location.pathname + window.location.search).toBe('/task-plans/next?reused=1&mock=rework&at=67');
});

it.each(['', '?at=0', '?at=-8', '?at=abc', '?at=Infinity'])('uses the active recording with no valid position (%s)', (suffix) => {
  setTransport(new MockTransport('accept'));
  window.history.replaceState(null, '', '/' + suffix);
  navigate('/jobs');
  expect(window.location.search).toBe('?mock=accept');
});

it('does not treat query parameters alone as an active recording', () => {
  window.history.replaceState(null, '', '/?mock=rework&at=67');
  replaceReplayPosition(69);
  expect(window.location.search).toBe('?mock=rework&at=67');
  const target = '/tasks/task%201?from=job%202';
  render(<Link href={target}>Task</Link>);
  expect(screen.getByRole('link').getAttribute('href')).toBe(target);
  navigate(target);
  expect(window.location.pathname + window.location.search).toBe(target);
});

it('updates just the current step without adding history, scrolling or changing the selected finding', () => {
  setTransport(new MockTransport('rework', 56));
  window.history.replaceState({ index: 1 }, '', '/reviews/one?mock=rework&at=56&tag=a&tag=b#finding');
  const count = window.history.length;
  replaceReplayPosition(58);
  expect(replayPosition()).toBe(58);
  expect(window.location.search + window.location.hash).toBe('?mock=rework&at=58&tag=a&tag=b#finding');
  replaceReplayPosition(Infinity);
  expect(replayPosition()).toBe(Infinity);
  expect(window.location.search + window.location.hash).toBe('?mock=rework&tag=a&tag=b#finding');
  expect(window.history.length).toBe(count);
  expect(window.history.state).toEqual({ index: 1 });
  expect(window.scrollTo).not.toHaveBeenCalled();
});

it('uses the active scenario and only the first position, without copying old route arguments', () => {
  setTransport(new MockTransport('cancel', 49));
  window.history.replaceState(null, '', '/jobs/one?mock=cancel&mock=accept&at=49&at=55&from=stale');
  render(<Link href="/jobs/two">Next</Link>);
  expect(screen.getByRole('link').getAttribute('href')).toBe('/jobs/two?mock=cancel&at=49');
});

it.skipIf(!scenarios().includes('rework')).each([56, 58, 67, undefined])(
  'only announces an actual step forward after a successful recorded judgement (start %s)', async (at) => {
    const advance = vi.fn();
    const transport = new MockTransport('rework', at, advance);
    const round = '/reviews/10000360000000000000000000000000';
    const findings = await transport.get<ReviewFindings>(`${round}/findings`);
    const { anchor } = findings.groups.flatMap((g) => g.members).find((m) => m.seat === 'seat-1')!;
    const decision = { anchor, decision: 'confirmed', reason: 'The candidate still shows draft.' };
    await expect(transport.post(`${round}/decisions`, { ...decision, reason: 'Other' })).rejects.toMatchObject({ status: 400 });
    expect(advance).not.toHaveBeenCalled();
    await transport.post(`${round}/decisions`, decision);
    await transport.post(`${round}/decisions`, decision);
    expect(advance.mock.calls).toEqual(at === 56 ? [[58]] : []);
  },
);
