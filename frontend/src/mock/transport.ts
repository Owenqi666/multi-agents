// Mock mode: no bridge. Replays a recorded sample scenario (docs/web-api/samples/<name>/,
// the format the bridge's recorder writes) and gives every submitted job one fixed timeline:
// queued for one poll, running for three, then the recorded outcome. It implements no
// business rules; a request the scenario never made answers 404.
//
// Reads answer from the recording up to a position (`?at=`, by default its end). Job
// submissions do not move it: a job replays the recorded job of that action through the
// fixed timeline, and the records around it stay as they were read at that position.
//
// A judgement on a finding is the one write that is not a job. Only the recorded judgement
// is replayed (same round, same finding of the same seat and attempt, same decision and
// reason); the position then moves to the reads the recording made right after it, so the
// findings read next include it. A follow-up question and a linked correction are jobs,
// but they speak about one finding in the user's own words, so they too are replayed only
// for the recorded finding (and, for the question, the recorded wording). Whatever the
// recording does not hold is refused in words that say this is a demonstration.

import { ApiError, UnrecordedRead, type Query, type Transport } from '../api/transport';
import type { ArtifactPage, Goal, Job, JobActivity, Onboarding, Project, ProjectPlan, Resource, ReviewRound, RunItem, Stage, TaskView } from '../api/types';
import { tx, joinList } from '../i18n';

interface Entry {
  seq: number;
  method: string;
  path: string;
  query: string | null;
  /** A job submission ({action, args}) or a judgement on a finding ({anchor, decision, reason}). */
  request_body: { action?: string; args?: Record<string, unknown> & { review_anchor?: unknown; question?: unknown; provider?: unknown }; anchor?: unknown; decision?: unknown; reason?: unknown } | null;
  status: number;
  response_file: string;
}

const indexes = import.meta.glob<Entry[]>('@samples/*/index.json', { import: 'default' });
const files = import.meta.glob<unknown>('@samples/*/*.json', { import: 'default' });

function load<T>(table: Record<string, () => Promise<unknown>>, scenario: string, file: string): Promise<T> | null {
  const key = Object.keys(table).find((k) => k.endsWith(`/${scenario}/${file}`));
  return key ? (table[key]!() as Promise<T>) : null;
}

export function scenarios(): string[] {
  return Object.keys(indexes).map((k) => k.split('/').slice(-2, -1)[0]!).sort();
}

function canonical(query: string | URLSearchParams | null, ignorePageSize = false): string {
  const params = new URLSearchParams(query ?? '');
  if (ignorePageSize) {
    params.delete('limit');
    params.delete('offset', '0');
  }
  params.sort();
  return params.toString();
}

interface Timeline {
  job: Job;
  polls: number;
  cancelled: boolean;
}

interface RecordedStep {
  kind: 'beforeRetry' | 'afterRetry' | 'cancelled' | 'interrupted' | 'delivery';
  path: string;
  at: number;
}

const ended = (job: Job): boolean => job.state === 'finished' || job.state === 'interrupted';

/** The same value whatever the order of its keys. */
const same = (a: unknown, b: unknown): boolean => {
  const flat = (v: unknown): string => JSON.stringify(v && typeof v === 'object' && !Array.isArray(v)
    ? Object.fromEntries(Object.entries(v as Record<string, unknown>).sort(([x], [y]) => x.localeCompare(y))) : v);
  return flat(a) === flat(b);
};

const DECISION: Record<string, string> = { confirmed: '确认存在', disputed: '存疑', deferred: '暂缓处理' };

const QUEUED_POLLS = 1;
const RUNNING_POLLS = 3;

export class MockTransport implements Transport {
  private entries: Entry[] | null = null;
  private loading: Promise<Entry[]> | null = null;
  private lastPost = 0;
  private timelines = new Map<string, Timeline>();
  /** Keep display hints on the specific copies we returned, outside the recorded JSON. */
  readonly outdated = new WeakMap<Goal | TaskView, { read: number; at: number; jobId: string }>();
  /** Reads answer from the requests recorded up to here. */
  private position: number;

  /** `at` starts the replay at that request number; by default (and for anything that is not
   *  a positive number) at the end of the recording. */
  constructor(private readonly scenario: string, at = Infinity, private readonly onAdvance?: (position: number) => void) {
    this.position = at > 0 ? at : Infinity;
  }

  /** The name of the recording, for the page to say that it is one. */
  get demoScenario(): string {
    return this.scenario;
  }

  get demoPosition(): number {
    return this.position;
  }

  private async all(): Promise<Entry[]> {
    if (this.entries) return this.entries;
    this.loading ??= (async () => {
      const p = load<Entry[]>(indexes, this.scenario, 'index.json');
      if (!p) throw new ApiError(404, 'not_found', tx('样例 {0} 不存在。可选：{1}', this.scenario, joinList(scenarios()) || tx('（未找到离线样例）')));
      this.entries = await p;
      return this.entries;
    })();
    return this.loading;
  }

  /** The requests the replay has reached. */
  private async reached(): Promise<Entry[]> {
    return (await this.all()).filter((e) => e.seq <= this.position);
  }

  private async body<T>(e: Entry): Promise<T> {
    const p = load<T>(files, this.scenario, e.response_file);
    if (!p) throw new ApiError(500, 'workspace_unavailable', tx('样例缺少 {0}', e.response_file));
    const v = await p;
    if (e.status >= 400) {
      const err = (v as { error?: { code?: string; message?: string; details?: Record<string, unknown> } }).error;
      // JobCenter follows the id in a busy response. A historical running snapshot without
      // a timeline on this page would never advance, even after repeated polls.
      const active = err?.details?.active_job_id;
      if (e.method === 'POST' && e.path === '/api/jobs' && err?.code === 'busy' && typeof active === 'string' && !this.timelines.has(active)) {
        throw this.refusal(() => tx('录制时有其他作业在运行。本页没有重放那个作业，无法跟踪进度。'));
      }
      throw new ApiError(e.status, err?.code ?? 'http_error', err?.message ?? '', err?.details ?? null);
    }
    return structuredClone(v) as T;
  }

  get recordingKey(): string {
    return `${this.scenario}/${this.position}`;
  }

  /** These are snapshots for display only. Giving the list to JobCenter would poll old
   *  jobs and prevent a replay using the same recorded id from starting. */
  async recordedJobs(): Promise<{ items: Job[] | null }> {
    const list = (await this.reached()).findLast((e) => e.method === 'GET' && e.path === '/api/jobs' && e.status === 200);
    if (!list) return { items: null };
    const { items } = await this.body<{ items: Job[] }>(list);
    return { items: items.filter(ended) };
  }

  /** Samples without a run list still have links into the activity they actually read.
   *  Two readings of the same job can show different attempts. Keep both positions. */
  async recordedSteps(): Promise<{ steps: RecordedStep[]; partial: boolean }> {
    const reads = (await this.reached()).filter((e) => e.method === 'GET' && e.status === 200);
    const steps: RecordedStep[] = [];
    for (const entry of reads) {
      if (/^\/api\/integrations\/[^/]+\/delivery$/.test(entry.path)) {
        steps.push({ kind: 'delivery', path: entry.path.slice('/api'.length, -'/delivery'.length), at: entry.seq });
        continue;
      }
      if (!/^\/api\/jobs\/[^/]+\/activity$/.test(entry.path)) continue;
      const activity = await this.body<JobActivity>(entry);
      const path = entry.path.slice('/api'.length, -'/activity'.length);
      const detail = reads.findLast((e) => e.seq <= entry.seq && e.path === `/api${path}`);
      if (!detail) continue;
      const job = await this.body<Job>(detail);
      if (!ended(job) || job.job_id !== activity.job_id || job.state !== activity.state) continue;
      const seats = activity.reviews.flatMap((review) => review.seats);
      const point = { path, at: entry.seq };
      if (job.state === 'interrupted') steps.push({ kind: 'interrupted', ...point });
      else if (job.exit_code === 130) steps.push({ kind: 'cancelled', ...point });
      else if (seats.some((s) => s.retryable)) steps.push({ kind: 'beforeRetry', ...point });
      else if (seats.some((s) => (s.attempt ?? 0) > 1)) steps.push({ kind: 'afterRetry', ...point });
    }
    return { steps, partial: (await this.all()).some((e) => e.seq > this.position) };
  }

  /** A later job can show that a detail is obsolete without recording its replacement.
   *  Follow only matching submissions and their own outcomes at this replay position. */
  private async *completedAfter(read: Entry, entries: Entry[], action: string, target: Record<string, unknown>) {
    const matches = (args: Job['args']) => Object.entries(target).every(([key, value]) => args?.[key] === value);
    for (const post of entries) {
      if (post === entries.at(-1)) break; // A receipt alone cannot retire a reading.
      if (post.seq <= read.seq || post.method !== 'POST' || post.path !== '/api/jobs' || post.status !== 202
        || post.request_body?.action !== action || !matches(post.request_body.args)) continue;
      const { job_id } = await this.body<{ job_id: string }>(post);
      const poll = entries.findLast((e) => e.seq > post.seq && e.method === 'GET' && e.path === `/api/jobs/${job_id}`);
      if (poll?.status !== 200) continue;
      const job = await this.body<Job>(poll);
      if (job.job_id !== job_id || job.action !== action || !matches(job.args)
        || job.state !== 'finished' || job.exit_code !== 0 || job.error) continue;
      yield { job, at: poll.seq };
    }
  }

  private async recordedRead<T>(read: Entry, entries: Entry[]): Promise<T> {
    if (!/^\/api\/resources\/(stage|review|project|task)\//.test(read.path)) return this.body<T>(read);
    const record = await this.body<Resource<Stage | ReviewRound | Project | TaskView>>(read);
    const { kind, id, data } = record;
    if (!data || record.lock_busy || read.path !== `/api/resources/${kind}/${id}`) return record as T;
    // The goal and the implementation report remain useful. Retire only the empty
    // list and its suggested first action, without reconstructing a new detail.
    if (kind === 'project' && 'project_id' in data && data.project_id === id) {
      for (const goal of data.goals) {
        if (!goal.goal_id || goal.project_id !== id || data.plans.some((p) => p.goal_id === goal.goal_id)) continue;
        for await (const { job, at } of this.completedAfter(read, entries, 'project.plan', { goal_id: goal.goal_id })) {
          const plan = job.result as Partial<ProjectPlan> | null;
          if (plan?.kind !== 'project_plan' || plan.status !== 'succeeded' || typeof plan.plan_id !== 'string' || !plan.plan_id
            || plan.goal?.project_id !== id || plan.goal.goal_id !== goal.goal_id) continue;
          this.outdated.set(goal, { read: read.seq, at, jobId: job.job_id });
          break;
        }
      }
    }
    if (kind === 'task' && 'tests' in data && data.task_run_id === id && data.candidate && data.implementation_attempt
      && data.next_action?.kind === 'task_test' && !data.tests.length && !data.reviews.length) {
      const target = { task_run_id: id, implementation_attempt: data.implementation_attempt };
      for await (const { job, at } of this.completedAfter(read, entries, 'task.test', target)) {
        const test = job.result;
        if (test?.task_run_id !== id || test.implementation_attempt !== data.implementation_attempt
          || test.candidate !== data.candidate || typeof test.test_attempt !== 'number' || test.test_attempt < 1) continue;
        this.outdated.set(data, { read: read.seq, at, jobId: job.job_id });
        break;
      }
    }
    if (kind !== 'stage' && kind !== 'review') return record as T;
    const stage = kind === 'stage';
    const action = stage ? 'project.stage.integrate' : 'integration.retry_review';
    const target = stage ? { stage_run_id: id } : { round_id: id };
    for await (const { job, at } of this.completedAfter(read, entries, action, target)) {
      if (stage) {
        if (!('stage_run_id' in data) || data.stage_run_id !== id || data.mode !== 'delegate' || data.integration !== null
          || job.result?.stage_run_id !== id || typeof job.result.integration_id !== 'string' || !job.result.integration_id) continue;
      } else {
        const review = job.result?.review as ReviewRound | undefined;
        if (!('round_id' in data) || data.round_id !== id || review?.round_id !== id
          || !data.snapshot_id || review.snapshot_id !== data.snapshot_id) continue;
        const advanced = review.seats?.some((seat) => data.seats.some((old) =>
          old.key === seat.key && (seat.current_attempt ?? 0) > (old.current_attempt ?? 0)));
        if (!advanced) continue;
      }
      const message = () => tx('第 {0} 步的{1}详情在第 {2} 步已过时。当前回放位置没有更新后的详情。', read.seq, stage ? tx('阶段') : tx('审核轮'), at);
      throw new UnrecordedRead(404, 'not_found', message(), null, message);
    }
    return record as T;
  }

  async get<T>(path: string, query?: Query): Promise<T> {
    const entries = await this.reached();
    const q = new URLSearchParams();
    for (const [k, v] of Object.entries(query ?? {})) if (v !== undefined && v !== null) q.set(k, String(v));
    if (!q.size && path === '/jobs') return { items: [...this.timelines.values()].map((t) => this.view(t, false)).reverse() } as T;
    const job = /^\/jobs\/([^/]+)$/.exec(path);
    if (!q.size && job && this.timelines.has(decodeURIComponent(job[1]!))) return this.view(this.timelines.get(decodeURIComponent(job[1]!))!, true) as T;
    const reads = entries.filter((e) => e.method === 'GET' && e.path === `/api${path}`);
    const find = (key: string) => reads.findLast((e) => canonical(e.query) === key);
    const exact = find(canonical(q));
    if (exact) return this.recordedRead<T>(exact, entries);

    const resource = /^\/resources\/([^/]+)\//.exec(path)?.[1];
    if (resource) {
      // Older samples lack optional detail fields. Keep history and attempt selectors.
      if (resource === 'task' || resource === 'review') q.delete('session_logs', '1');
      if (resource === 'task' || resource === 'plan') q.delete('implementation', '1');
      if (resource === 'goal') q.delete('owner', '1');
      // The retry sample only recorded the review with its history included.
      const detail = find(canonical(q)) ?? (resource === 'review' && !q.size ? find('history=1') : undefined);
      if (detail?.status === 200) return this.recordedRead<T>(detail, entries);
    } else if (path.startsWith('/artifacts/')) {
      // A different page size gives the same bytes only when the entire tail fits.
      const key = canonical(q, true);
      const sameOffset = reads.findLast((e) => canonical(e.query, true) === key);
      const size = q.get('limit') ?? '65536';
      const limit = Number(size);
      if (sameOffset?.status === 200 && /^\d{1,10}$/.test(size) && limit > 0 && limit <= 65536) {
        const page = await this.body<ArtifactPage>(sameOffset);
        // A held read returns no bytes and does not depend on the requested page size.
        if (page.lock_busy === true && page.next_offset === null && page.byte_count === null && page.text === null) return page as T;
        if (page.next_offset === null && page.byte_count !== null && page.byte_count - page.offset <= limit) return page as T;
      }
    } else if (q.size === 1) {
      const base = find('');
      const ref = q.get('baseline');
      const kind = q.get('kind');
      if (base?.status === 200 && path === '/workspace/onboarding' && ref) {
        const check = await this.body<Onboarding>(base);
        const atHead = ref === 'HEAD' || ref === check.head || check.branches?.some((b) => b.name === ref && b.head === check.head);
        if (check.head && check.baseline === check.head && atHead) return check as T;
      }
      if (base?.status === 200 && path === '/runs' && kind) {
        const { items } = await this.body<{ items: RunItem[] }>(base);
        return { items: items.filter((item) => item.kind === kind) } as T;
      }
    }
    throw new UnrecordedRead(404, 'not_found', tx('模拟样例里没有这次读取。'));
  }

  async post<T>(path: string, body: unknown): Promise<T> {
    const entries = await this.all();
    const judged = /^\/reviews\/([^/]+)\/decisions$/.exec(path);
    if (judged) return this.judgement<T>(entries, path, body as Entry['request_body']);
    const cancel = /^\/jobs\/([^/]+)\/cancel$/.exec(path);
    if (cancel) {
      const t = this.timelines.get(decodeURIComponent(cancel[1]!));
      if (!t || this.state(t) !== 'running') throw new ApiError(409, 'job_unavailable', tx('只有运行中的作业可以取消。'));
      t.cancelled = true;
      return { job_id: t.job.job_id, state: 'cancelling' } as T;
    }
    const sent = body as NonNullable<Entry['request_body']>;
    const action = sent.action;
    const reached = entries.filter((e) => e.seq <= this.position);
    let posts = reached.filter((e) => e.method === 'POST' && e.path === '/api/jobs' && e.request_body?.action === action);
    if (!posts.length) throw this.refusal(() => tx('回放到这一步时，录制的样例里还没有「{0}」这次提交。', action ?? ''));
    // What the user writes about one finding is replayed only for the recorded finding, and a
    // question only in the recorded wording: the recorded answer answers nothing else.
    const anchor = sent.args?.review_anchor;
    if (anchor !== undefined) {
      const about = posts.filter((e) => same(e.request_body?.args?.review_anchor, anchor));
      if (!about.length) throw this.refusal(() => tx('录制的样例里没有对这条意见做过这个操作。'));
      posts = about;
      if (action === 'review.followup') {
        const asked = posts.filter((e) => e.request_body?.args?.question === sent.args?.question);
        if (!asked.length) throw this.refusal(() => tx('只能回放录制过的那一次追问，问题要照原样填：「{0}」', String(posts[0]!.request_body?.args?.question ?? '')));
        posts = asked;
      }
    }
    // An environment check belongs to one provider.
    if (sent.args && 'provider' in sent.args) {
      posts = posts.filter((e) => e.request_body?.args?.provider === sent.args?.provider);
      if (!posts.length) throw this.refusal(() => tx('录制的样例里没有检查过这个提供方。'));
    }
    const hit = posts.find((e) => e.seq > this.lastPost) ?? posts[posts.length - 1]!;
    this.lastPost = hit.seq;
    const receipt = await this.body<{ job_id: string; state: string }>(hit);
    const polls = reached.filter((e) => e.method === 'GET' && e.path === `/api/jobs/${receipt.job_id}`);
    const final = polls.length ? await this.body<Job>(polls[polls.length - 1]!) : null;
    // A receipt or a running snapshot alone cannot end a replay.
    if (!final || !ended(final) || final.job_id !== receipt.job_id || final.action !== action) {
      throw this.refusal(() => tx('这个位置还没有录制到作业结束。请打开完整的样例再试。'));
    }
    this.timelines.set(receipt.job_id, { job: final, polls: 0, cancelled: false });
    return receipt as T;
  }

  /** A write the recording does not hold. The page shows the message of an invalid request. */
  private refusal(why: () => string): ApiError {
    const message = () => tx('这是演示。') + why();
    return new ApiError(400, 'invalid_request', message(), null, message);
  }

  /** A judgement on a finding. Only the judgement the recording holds is replayed: the same
   *  round, the same finding of the same seat and attempt, the same decision and reason.
   *  Anything else is refused, in words that say why. */
  private async judgement<T>(entries: Entry[], path: string, sent: Entry['request_body']): Promise<T> {
    const recorded = entries.filter((e) => e.method === 'POST' && e.path === `/api${path}` && same(e.request_body?.anchor, sent?.anchor));
    const hit = recorded.find((e) => e.request_body?.decision === sent?.decision && e.request_body?.reason === sent?.reason);
    if (!hit) {
      const known = recorded[0]?.request_body;
      throw this.refusal(() => known
        ? tx('只能回放录制过的那一次判断：选「{0}」，理由填「{1}」。别的判断不会被记录。', tx(DECISION[String(known.decision)] ?? String(known.decision)), String(known.reason))
        : tx('录制的样例里没有对这条意见记录过判断。'));
    }
    // What is read next is what the recording read right after this judgement: the reads up
    // to its next write, and no further.
    const response = await this.body<T>(hit);
    const next = entries.find((e) => e.method === 'POST' && e.seq > hit.seq);
    const through = next ? next.seq - 1 : Infinity;
    if (through > this.position) {
      this.position = through;
      this.onAdvance?.(through);
    }
    return response;
  }

  private state(t: Timeline): Job['state'] {
    if (t.polls < QUEUED_POLLS) return 'queued';
    if (t.polls < QUEUED_POLLS + RUNNING_POLLS) return t.cancelled ? 'cancelling' : 'running';
    return 'finished';
  }

  /** The job as the timeline says now; each poll moves it one step. */
  private view(t: Timeline, poll: boolean): Job {
    const state = this.state(t);
    if (poll) t.polls += 1;
    if (state !== 'finished') {
      return { ...t.job, state, exit_code: null, result: null, error: null, artifacts: null, stderr_tail: null, finished_at: null,
        cancel_requested_at: t.cancelled ? t.job.cancel_requested_at ?? new Date().toISOString() : null };
    }
    if (t.cancelled && t.job.exit_code !== 130) {
      // Cancelled here, not in the recording: what the recorded job produced did not happen.
      return { ...t.job, exit_code: 130, result: null, error: { code: 'cli_cancelled', message: 'cancelled' }, error_kind: 'cancelled', resources: [], artifacts: null, stderr_tail: '' };
    }
    return t.job;
  }
}
