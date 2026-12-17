// Reading records with the lock rules of the contract:
// - locking reads wait for the initial job list. While a CLI job is unfinished, the last
//   content stays on screen with the time it was read, or the page says it can be read after the job;
// - a lock_busy answer is treated the same way;
// - locking reads go out one at a time, never in parallel;
// - other records may be re-read while a job runs, at most every 5 seconds.

import { useEffect, useMemo, useRef, useState, useSyncExternalStore } from 'react';
import { jobs, useJobs } from './jobs';

export interface ReadState<T> {
  data: T | null;
  /** When data was read (ISO). */
  readAt: string | null;
  /** The last read was held, or failed with an older copy still available. */
  stale: boolean;
  error: unknown;
  loading: boolean;
  reload?: () => void;
}

interface Cached {
  data: unknown;
  readAt: string;
  sequence: number;
}

const cache = new Map<string, Cached>();
let sequence = 0;

function snapshot<T>(key: string | null, loading: boolean, held = false, error: unknown = null): ReadState<T> {
  const cached = key ? cache.get(key) : undefined;
  return {
    data: (cached?.data as T | undefined) ?? null,
    readAt: cached?.readAt ?? null,
    stale: held || (!!cached && error !== null),
    loading,
    error,
  };
}

// Reads in flight, so actions can wait until the page shows the state after a job instead of
// offering a button from the reading before it.
let inflight = 0;
const inflightListeners = new Set<() => void>();
function setInflight(delta: number): void {
  inflight += delta;
  inflightListeners.forEach((l) => l());
}
export function useReadsInFlight(): number {
  return useSyncExternalStore((l) => { inflightListeners.add(l); return () => inflightListeners.delete(l); }, () => inflight);
}
let chain: Promise<unknown> = Promise.resolve();

function serial<T>(fn: () => Promise<T>): Promise<T> {
  const next = chain.then(fn, fn);
  chain = next.catch(() => undefined);
  return next;
}

/** Whether a response is the bridge's lock_busy answer rather than the record. */
export function lockBusy(value: unknown): boolean {
  if (!value || typeof value !== 'object') return false;
  const v = value as { lock_busy?: boolean; unavailable_code?: string };
  return v.lock_busy === true || v.unavailable_code === 'lock_busy';
}

export interface ReadOptions {
  locking: boolean;
  /** Poll non-locking reads during jobs. 'refresh' also marks the read as loading
   *  until the newest poll answers, for views that list currently available actions. */
  pollWhileJob?: boolean | 'refresh';
  /** Skip the read entirely (missing id, collapsed panel). */
  enabled?: boolean;
}

const POLL_MS = 5000;
export const HELD = Symbol('lock held');

/** Wait for other locking reads and check the job state again when it's time to send. */
export function readWithLock<T>(fetcher: () => Promise<T | typeof HELD>): Promise<T | typeof HELD> {
  return serial(() => jobs.idle ? fetcher() : Promise.resolve(HELD));
}

export function useRead<T>(key: string | null, fetcher: () => Promise<T>, opts: ReadOptions): ReadState<T> & { reload: () => void } {
  const { active, submitting, generation, ready } = useJobs();
  const booting = opts.locking && !ready;
  // From the click that submits a job until it ends, the lock may be taken at any moment.
  const locked = active !== null || submitting !== null;
  const enabled = (opts.enabled ?? true) && key !== null;
  const fetchRef = useRef(fetcher);
  fetchRef.current = fetcher;
  const [nonce, setNonce] = useState(0);
  // A key change takes effect during render. Even one frame of the previous record
  // under a new URL could put its draft or approval next to the wrong candidate.
  const request = useMemo(() => ({ key: enabled ? key : null }), [key, enabled, booting, locked, generation, nonce, opts.locking, opts.pollWhileJob]);
  const [result, setResult] = useState<{ request: typeof request; state: ReadState<T> }>();
  const state = result?.request === request ? result.state : snapshot<T>(request.key, enabled);

  useEffect(() => {
    const key = request.key;
    if (!key || booting) return;
    let alive = true;
    let pending = 0;
    let lastReply = 0;
    let latest = 0;
    const refresh = opts.pollWhileJob === 'refresh';
    const fetch = fetchRef.current;
    const publish = (state: ReadState<T>) => setResult({ request, state });
    const run = async (): Promise<void> => {
      if (opts.locking && locked) { publish(snapshot<T>(key, false, true)); return; }
      if (refresh && latest) publish(snapshot<T>(key, true));
      const ticket = ++sequence;
      latest = ticket;
      pending++;
      setInflight(1);
      try {
        // A locking read waits its turn in the queue; if a job started meanwhile it is not sent.
        const value = await (opts.locking ? readWithLock<T>(() => alive ? fetch() : Promise.resolve(HELD)) : fetch());
        if (!alive || ticket < lastReply) return;
        lastReply = ticket;
        const held = value === HELD || lockBusy(value);
        if (!held && ticket > (cache.get(key)?.sequence ?? 0)) {
          cache.set(key, { data: value, readAt: new Date().toISOString(), sequence: ticket });
        }
        publish(snapshot<T>(key, refresh && ticket < latest, held));
      } catch (error) {
        if (!alive || ticket < lastReply) return;
        lastReply = ticket;
        publish(snapshot<T>(key, refresh && ticket < latest, false, error));
      } finally {
        if (alive) {
          pending--;
          setInflight(-1);
        }
      }
    };
    void run();
    let timer: ReturnType<typeof setInterval> | null = null;
    if (opts.pollWhileJob && !opts.locking && locked) timer = setInterval(() => void run(), POLL_MS);
    return () => {
      alive = false;
      if (pending) setInflight(-pending);
      if (timer) clearInterval(timer);
    };
  }, [request, booting, locked, opts.locking, opts.pollWhileJob]);

  return { ...state, reload: () => setNonce((n) => n + 1) };
}

/** Keep a value next to the reads, under its own key; it is forgotten together with them. */
export function remember<T>(key: string, data: T): void {
  cache.set(key, { data, readAt: new Date().toISOString(), sequence: ++sequence });
}

export function recall<T>(key: string): { data: T; readAt: string } | null {
  const c = cache.get(key);
  return c ? { data: c.data as T, readAt: c.readAt } : null;
}

/** Forget what was read, so that every page reads its records again instead of starting
 *  from the last answer (used when a page could not be drawn from it). */
export function forgetReads(): void {
  cache.clear();
}

/** Test hook: forget everything read so far. */
export function clearReadCache(): void {
  cache.clear();
  inflight = 0;
}
