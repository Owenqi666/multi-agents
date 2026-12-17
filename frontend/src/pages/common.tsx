import { useRef, type ReactNode } from 'react';
import { api, isLockingKind } from '../api/client';
import { lockBusy, useRead } from '../api/reads';
import type { Query } from '../api/transport';
import type { ArtifactRef, NextAction, Resource, RoleRequest, Stage } from '../api/types';
import { actionLabel, KIND_LABEL, nextText, shortId } from '../app/labels';
import { Link, to } from '../app/router';
import { Requested, Unconfirmed } from '../components/Badge';
import { reportedFull } from '../stage/models';
import { tx } from '../i18n';

export function Page({ kicker, title, aside, children }: { kicker?: ReactNode; title: ReactNode; aside?: ReactNode; children: ReactNode }) {
  return (
    <article className="page-body">
      <header className="page-head">
        <div>
          {kicker ? <p className="kicker">{kicker}</p> : null}
          <h1>{title}</h1>
        </div>
        {aside ? <div className="page-aside">{aside}</div> : null}
      </header>
      {children}
    </article>
  );
}

export function Section({ title, note, children, id }: { title: string; note?: ReactNode; children: ReactNode; id?: string }) {
  return (
    <section className="section" id={id}>
      <div className="section-head">
        <h2>{title}</h2>
        {note ? <p className="section-note">{note}</p> : null}
      </div>
      <div className="section-body">{children}</div>
    </section>
  );
}

export function Facts({ rows }: { rows: [string, ReactNode][] }) {
  return (
    <dl className="facts-grid">
      {rows.map(([k, v]) => (
        <div key={k}><dt>{k}</dt><dd>{v}</dd></div>
      ))}
    </dl>
  );
}

const ROUTE_OF: Record<string, string> = {
  project: 'projects', consultation: 'consultations', goal: 'goals', 'project-plan': 'plans', stage: 'stages',
  plan: 'task-plans', task: 'tasks', integration: 'integrations', review: 'reviews', 'task-review': 'reviews',
  snapshot: 'snapshots',
};

/** A link to a record by kind and opaque id. */
export function RecordLink({ kind, id, label }: { kind: string; id: string; label?: ReactNode }) {
  const base = ROUTE_OF[kind];
  const text = label ?? <>{KIND_LABEL[kind] ?? kind} <code>{shortId(id)}</code></>;
  return base ? <Link href={to(base, id)}>{text}</Link> : <span>{text}</span>;
}

type LogLabel = {
  log: 'command' | 'test' | 'frozen' | 'plan' | 'advisor' | 'session';
  command?: number | string;
  attempt?: number | string;
  seat?: number | string;
  index?: number | string;
  stream?: string;
};

export function sessionTitle(attempt: number | string, seat?: string | null): string {
  return seat == null ? tx('实施尝试 {0}', attempt) : tx('席位 {0} · 尝试 {1}', seat, attempt);
}

/** Old links and artifact names are literal. Only our own templates follow the page language. */
export function logTitle(query: URLSearchParams): string {
  const title = query.get('title');
  if (title !== null) return title;
  const action = query.get('action');
  const command = query.get('command') ?? '';
  const attempt = query.get('attempt') ?? '';
  const stream = query.get('stream');
  const index = query.get('index') ?? '';
  const seat = query.get('seat');
  switch (query.get('log')) {
    case 'job': return action === null || stream === null ? tx('日志') : `${actionLabel(action)} ${stream}`;
    case 'command': return tx('命令 {0} {1}', command, stream ?? '');
    case 'test': return tx('测试 {0} · 命令 {1} · {2}', attempt, command, stream ?? tx('日志'));
    case 'frozen': return tx('冻结日志 · 命令 {0} · {1}', command, stream ?? tx('日志'));
    case 'plan': return index ? tx('规划日志 {0}', index) : tx('规划日志');
    case 'advisor':
      if (seat === null) return tx('日志');
      return index ? tx('顾问 {0} · {1} {2}', seat, stream ?? tx('日志'), index)
        : `${tx('顾问 {0}', seat)} · ${stream ?? tx('日志')}`;
    case 'session': return `${sessionTitle(attempt, seat)} · ${stream ?? tx('会话输出')}`;
    default: return tx('日志');
  }
}

export function ArtifactLinks({ artifacts, label, linkText, locking = false }: {
  artifacts: readonly ArtifactRef[];
  label?: (artifact: ArtifactRef) => LogLabel | undefined;
  linkText?: (artifact: ArtifactRef) => string;
  locking?: boolean;
}) {
  if (!artifacts.length) return null;
  return (
    <ul className="plain-list">
      {artifacts.map((artifact) => {
        const fields = label?.(artifact) ?? { title: artifact.key ?? artifact.stream };
        const query = new URLSearchParams();
        for (const [key, value] of Object.entries(fields)) {
          if (value != null) query.set(key, String(value));
        }
        const title = logTitle(query);
        if (locking) query.set('locking', '1');
        return (
          <li key={artifact.artifact_id}>
            <Link href={`${to('logs', artifact.artifact_id)}?${query}`} aria-label={linkText ? title : undefined}>{linkText?.(artifact) ?? title}</Link>
            {artifact.byte_count !== undefined ? <span className="stamp"> {artifact.byte_count.toLocaleString('en-US')} {tx('字节')}</span> : null}
          </li>
        );
      })}
    </ul>
  );
}

/** Model evidence: the reported model and effort, or 未确认; the request marked 请求. */
export function Evidence({ reportedModel, reportedEffort, request }: {
  reportedModel: string | null | undefined;
  reportedEffort: string | null | undefined;
  request?: RoleRequest | { model?: string | null; effort?: string | null } | null;
}) {
  const rm = reportedModel ?? null;
  const re = reportedEffort ?? null;
  return (
    <span className="evidence-line">
      {rm === null ? <Unconfirmed what={tx('模型')} /> : <span className="ev-model">{reportedFull(rm)}</span>}
      <span className="ev-effort">{tx('档位')} {re === null ? <Unconfirmed what={tx('档位')} /> : re}</span>
      {request?.model ? <Requested>{request.model}{request.effort ? ` · ${request.effort}` : ''}</Requested> : null}
    </span>
  );
}

/** Read one resource with the lock rules applied by kind. */
export function useResource<T>(kind: string, id: string | null | undefined, query?: Query, opts: { pollWhileJob?: boolean; enabled?: boolean } = {}) {
  const key = id ? `${kind}/${id}?${JSON.stringify(query ?? {})}` : null;
  return useRead<Resource<T>>(key, () => api.resource<T>(kind, id!, query), {
    locking: isLockingKind(kind),
    pollWhileJob: opts.pollWhileJob ?? !isLockingKind(kind),
    enabled: opts.enabled,
  });
}

const invalidStage = new Error('Stage does not match request');

/** Check both identifiers before either timeline can cache an answer as successful. */
export function useStageRecord(id: string | null) {
  const read = useRead(id ? `timeline-stage/${id}` : null, async () => {
    const record = await api.resource<Stage>('stage', id!);
    if (lockBusy(record)) return record;
    if (record?.kind !== 'stage' || record.id !== id || record.data?.stage_run_id !== id) throw invalidStage;
    return record;
  }, { locking: true });
  return {
    ...read,
    data: read.data?.data ?? null,
    error: read.error === invalidStage ? tx('阶段记录与请求不符，请重新读取。') : read.error,
  };
}

/** For a row a link pointed at (a stage of a plan, a card of a stage): the returned ref
 *  scrolls it into view once, when it first appears. */
export function useLocate(target: string | null): (el: HTMLElement | null) => void {
  const done = useRef<string | null>(null);
  return (el) => {
    if (!el || target === null || done.current === target) return;
    done.current = target;
    el.scrollIntoView?.({ block: 'center' });
  };
}

/** Plain-text block for structured values the page does not lay out field by field. */
export function Raw({ value, label = tx('原始内容') }: { value: unknown; label?: string }) {
  return (
    <details className="raw">
      <summary>{label}</summary>
      <pre>{JSON.stringify(value, null, 2)}</pre>
    </details>
  );
}

export const pluralSeat = (n: number): string => (n > 1 ? tx('双席') : tx('单席'));

/** The next step the readback offers, in words, with the backend's sentence kept small. */
export function NextNote({ next, fallback }: { next: NextAction | null | undefined; fallback?: string }) {
  const text = nextText(next) ?? fallback ?? null;
  if (!text) return null;
  return (
    <span className="next-note">
      {text}
      {next?.detail && next.detail !== text ? <span className="next-detail">{next.detail}</span> : null}
    </span>
  );
}
