import { webcrypto } from 'node:crypto';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { api } from '../api/client';

const keys: (string | null)[] = [];
let outcome: number;
beforeEach(() => {
  keys.length = 0;
  outcome = 0;
  vi.stubGlobal('crypto', webcrypto);
  vi.stubGlobal('fetch', async (_path: string, options: RequestInit) => {
    keys.push(new Headers(options.headers).get('Idempotency-Key'));
    if (outcome === 0) throw new Error('confirmation lost');
    const body = outcome === 202 ? { job_id: 'ack', state: 'queued' } : {};
    return Response.json(body, { status: outcome });
  });
});

afterEach(() => {
  vi.unstubAllGlobals();
  sessionStorage.clear();
});

it('retains only unresolved HTTP intents, including across malformed and missing confirmations', async () => {
  const args = { goal_id: 'my-project', feedback: 'private feedback', options: { a: 1, b: false } };
  const send = (repository = '/one') => api.submit('project.owner.work', args, repository);
  await expect(send()).rejects.toMatchObject({ code: 'confirmation_unknown' });
  expect(keys[0]).toBeTruthy();
  expect(JSON.stringify(sessionStorage)).not.toContain(args.feedback);
  outcome = 503;
  await expect(api.submit('project.owner.work', { ...args, options: { b: false, a: 1 } }, '/one')).rejects.toThrow();
  expect(keys[1]).toBe(keys[0]);
  outcome = 200; // successful HTTP without a usable receipt
  await expect(send()).rejects.toMatchObject({ code: 'confirmation_unknown' });
  expect(keys[2]).toBe(keys[0]);
  outcome = 202;
  await send('/two');
  await api.submit('project.owner.work', { ...args, feedback: 'another request' }, '/one');
  expect(keys[3]).not.toBe(keys[0]);
  expect(keys[4]).not.toBe(keys[0]);
  await send();
  expect(keys[5]).toBe(keys[0]);
  await send();
  expect(keys[6]).not.toBe(keys[0]);
  expect(sessionStorage.length).toBe(0);
});

it('retires a definitively refused intent and leaves cancellation alone', async () => {
  outcome = 409;
  await expect(api.submit('project.confirm', {})).rejects.toMatchObject({ status: 409 });
  expect(keys[0]).toBeTruthy();
  outcome = 202;
  await api.submit('project.confirm', {});
  expect(keys[1]).not.toBe(keys[0]);
  await api.cancel('ack');
  expect(keys[2]).toBeNull();
});

it('keeps an in-page retry possible when session storage is unavailable', async () => {
  vi.stubGlobal('sessionStorage', { getItem() { throw new Error('blocked'); } });
  await expect(api.submit('project.confirm', {})).rejects.toThrow();
  outcome = 202;
  await api.submit('project.confirm', {});
  expect(keys[0]).toBeTruthy();
  expect(keys[1]).toBe(keys[0]);
});
