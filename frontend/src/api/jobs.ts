// One place that knows about jobs: which CLI job is unfinished, polling it every second,
// finding it again after a page refresh, submitting with duplicate protection, cancelling.
// Pages read `generation` to re-read their records once after a job ends.

import { useSyncExternalStore } from 'react';
import { api } from './client';
import { ApiError } from './transport';
import { isUnfinished, type Job } from './types';

export const ENVIRONMENT_ACTION = 'environment.refresh';
const isCli = (job: Pick<Job, 'action'>): boolean => job.action !== ENVIRONMENT_ACTION;

export interface JobCenterState {
  /** The unfinished CLI job, if any. Environment checks never hold the repository lock. */
  active: Job | null;
  /** Unfinished environment checks, by provider. */
  environment: Record<string, Job>;
  /** Recent jobs, newest first, as last read from GET /api/jobs. */
  recent: Job[];
  /** Bumps whenever a job finishes, so pages read their records once more. */
  generation: number;
  /** An action that was clicked and has not got a job id back yet. */
  submitting: string | null;
  /** The first job list has been restored. */
  ready: boolean;
  /** A job just ended; pages are about to read again, so actions wait a moment. */
  settling: boolean;
}

export type SubmitResult = { job: Job } | { busy: string | null };

const POLL_MS = 1000;
const jobProgress: Record<Job['state'], number> = { queued: 0, running: 1, cancelling: 2, finished: 3, interrupted: 3 };

export class JobCenter {
  private state: JobCenterState = { active: null, environment: {}, recent: [], generation: 0, submitting: null, ready: false, settling: false };
  private initialRequest: Promise<void> | null = null;
  private retryTimer: ReturnType<typeof setTimeout> | null = null;
  private settleTimer: ReturnType<typeof setTimeout> | null = null;
  private listeners = new Set<() => void>();
  private watched = new Map<string, Job>();
  private finished = new Map<string, Job>();
  private waiters = new Map<string, ((job: Job) => void)[]>();
  private pollListeners = new Set<(job: Job) => void>();
  private timer: ReturnType<typeof setTimeout> | null = null;
  private polling = false;
  private listVersion = 0;
  private lastListHead: Job | undefined;
  private historicalChecks = new Set<string>();

  subscribe = (listener: () => void): (() => void) => {
    this.listeners.add(listener);
    return () => this.listeners.delete(listener);
  };

  getState = (): JobCenterState => this.state;

  /** Called with every answer of the one-second job poll, so a page can follow a running
   *  job (its activity, for example) without a timer of its own. */
  onPoll = (listener: (job: Job) => void): (() => void) => {
    this.pollListeners.add(listener);
    return () => this.pollListeners.delete(listener);
  };

  /** Tests only: forget every job and timer. */
  reset(): void {
    if (this.timer) clearTimeout(this.timer);
    if (this.retryTimer) clearTimeout(this.retryTimer);
    if (this.settleTimer) clearTimeout(this.settleTimer);
    this.timer = this.retryTimer = this.settleTimer = null;
    this.listVersion++;
    this.lastListHead = undefined;
    this.historicalChecks.clear();
    this.finished.clear();
    this.watched.clear();
    this.waiters.clear();
    this.set({ active: null, environment: {}, recent: [], generation: 0, submitting: null, ready: false, settling: false });
  }

  private set(patch: Partial<JobCenterState>): void {
    this.state = { ...this.state, ...patch };
    for (const l of this.listeners) l();
  }

  /** After a page load or refresh: find unfinished jobs again from the job list. */
  async init(): Promise<void> {
    if (this.state.ready) return;
    if (!this.initialRequest) {
      this.initialRequest = this.restoreJobs().finally(() => { this.initialRequest = null; });
    }
    await this.initialRequest;
  }

  private async restoreJobs(): Promise<void> {
    try {
      const { items } = await api.jobs();
      this.adoptList(items);
      this.set({ ready: true });
    } catch {
      // Leave repository reads held until the bridge can tell us about its active jobs.
      this.retryTimer ??= setTimeout(() => {
        this.retryTimer = null;
        void this.init();
      }, POLL_MS);
    }
  }

  async refreshRecent(): Promise<void> {
    if (!this.state.ready) return this.init();
    const version = ++this.listVersion;
    try {
      const { items } = await api.jobs();
      if (version === this.listVersion) this.adoptList(items);
    } catch {
      /* the list is a convenience; the watched jobs carry the state */
    }
  }

  private adoptList(items: Job[]): void {
    // A check can finish before its 202 arrives (or the receipt can be lost).
    // The bridge lists newest first. Use its previous head and creation order
    // to keep startup and backfilled history quiet even if the window rolled.
    const previous = this.lastListHead;
    const older = (job: Job) => !!(previous?.created_at && job.created_at && job.created_at < previous.created_at);
    let newEntry = this.state.ready;
    let checks = 0;
    for (const job of items) {
      const id = job.job_id;
      if (id === previous?.job_id || older(job)) newEntry = false;
      if (this.finished.has(id)) continue;
      if (isUnfinished(job) || this.watched.has(id) || this.waiters.has(id)) {
        this.watch(job);
        continue;
      }
      this.finished.set(id, job);
      if (isCli(job)) continue;
      if (newEntry) checks++;
      else this.historicalChecks.add(id);
    }
    if (items[0] && !older(items[0])) this.lastListHead = items[0];
    const recent = items.map((job) => this.finished.get(job.job_id) ?? this.watched.get(job.job_id) ?? job);
    this.set({ recent, ...(checks ? this.completion(checks) : {}) });
  }

  /** True once the initial job list is known and no CLI job can be taking the lock. */
  get idle(): boolean {
    return this.state.ready && this.state.active === null && this.state.submitting === null;
  }

  /** Submit an action. While a CLI job is unfinished or a click is still on its way, nothing
   *  is sent: the page points at the running job instead. A 409 busy from the bridge says
   *  the same with the id of the job that holds it. */
  async submit(action: string, args: Record<string, unknown>, repository?: string): Promise<SubmitResult> {
    const cli = action !== ENVIRONMENT_ACTION;
    if (cli && (this.state.active || this.state.submitting)) return { busy: this.state.active?.job_id ?? null };
    if (cli) this.set({ submitting: action });
    try {
      const receipt = await api.submit(action, args, repository);
      this.listVersion++;
      const job: Job = { job_id: receipt.job_id, action, state: receipt.state as Job['state'], exit_code: null, result: null, error: null, args };
      // An explicit retry after reload can confirm an initially historical
      // check. Refresh the reads once, without moving the old job to the front.
      if (!cli && this.historicalChecks.delete(job.job_id)) this.set(this.completion());
      else this.watch(job);
      return { job };
    } catch (e) {
      if (e instanceof ApiError && e.code === 'busy') {
        const id = (e.details?.active_job_id as string | undefined) ?? null;
        if (id) void this.track(id);
        return { busy: id };
      }
      throw e;
    } finally {
      if (cli) this.set({ submitting: null });
    }
  }

  async cancel(jobId: string): Promise<void> {
    await api.cancel(jobId);
    await this.pollOnce(jobId);
  }

  /** Resolves with the job once it is no longer queued, running or cancelling. */
  waitFor(jobId: string): Promise<Job> {
    const known = this.finished.get(jobId);
    if (known) return Promise.resolve(known);
    return new Promise((resolve) => this.waiters.set(jobId, [...(this.waiters.get(jobId) ?? []), resolve]));
  }

  /** Start following a job we only know the id of (from a 409 busy). */
  async track(jobId: string): Promise<void> {
    if (this.watched.has(jobId) || this.finished.has(jobId)) return;
    try {
      this.watch(await api.job(jobId));
    } catch {
      /* the job list will show it */
    }
  }

  private watch(job: Job): void {
    const current = this.watched.get(job.job_id);
    if (this.finished.has(job.job_id) || (current && jobProgress[job.state] < jobProgress[current.state])) return;
    if (isUnfinished(job)) this.watched.set(job.job_id, job);
    this.publish(job);
    this.schedule();
  }

  private completion(count = 1): Pick<JobCenterState, 'generation' | 'settling'> {
    if (this.settleTimer) clearTimeout(this.settleTimer);
    this.settleTimer = setTimeout(() => { this.settleTimer = null; this.set({ settling: false }); }, 400);
    return { generation: this.state.generation + count, settling: true };
  }

  private publish(job: Job): void {
    const unfinished = isUnfinished(job);
    const patch: Partial<JobCenterState> = unfinished ? {} : this.completion();
    if (isCli(job)) {
      if (unfinished) patch.active = job;
      else if (this.state.active?.job_id === job.job_id) patch.active = null;
    } else {
      const provider = String((job.args as { provider?: string } | null | undefined)?.provider ?? job.job_id);
      const environment = { ...this.state.environment };
      if (unfinished) environment[provider] = job;
      else if (environment[provider]?.job_id === job.job_id) delete environment[provider];
      patch.environment = environment;
    }
    const recent = [job, ...this.state.recent.filter((j) => j.job_id !== job.job_id)];
    patch.recent = recent;
    if (!unfinished) {
      this.watched.delete(job.job_id);
      this.finished.set(job.job_id, job);
      for (const resolve of this.waiters.get(job.job_id) ?? []) resolve(job);
      this.waiters.delete(job.job_id);
    }
    this.set(patch);
  }

  private schedule(): void {
    if (this.polling || this.timer || !this.watched.size) return;
    this.timer = setTimeout(() => {
      this.timer = null;
      this.polling = true;
      void Promise.all([...this.watched.keys()].map((id) => this.pollOnce(id))).finally(() => {
        this.polling = false;
        this.schedule();
      });
    }, POLL_MS);
  }

  private async pollOnce(jobId: string): Promise<void> {
    try {
      const job = await api.job(jobId);
      const before = this.watched.get(jobId);
      if (job.job_id !== jobId || this.finished.has(jobId) || (before && jobProgress[job.state] < jobProgress[before.state])) return;
      if (!before || before.state !== job.state) this.watch(job);
      else this.watched.set(jobId, job);
      for (const listener of this.pollListeners) listener(job);
    } catch {
      /* keep polling; the bridge may be restarting */
    }
  }
}

export const jobs = new JobCenter();

export function useJobs(): JobCenterState {
  return useSyncExternalStore(jobs.subscribe, jobs.getState);
}
