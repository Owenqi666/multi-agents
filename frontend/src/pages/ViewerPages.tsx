import { useEffect, useState } from 'react';
import { api } from '../api/client';
import { useJobs } from '../api/jobs';
import { HELD, lockBusy, readWithLock, useRead } from '../api/reads';
import { ApiError, errorText } from '../api/transport';
import type { ArtifactPage, Diff, FrozenFile } from '../api/types';
import { useArchiveMode } from '../api/workspace';
import { shortId } from '../app/labels';
import { Link, to } from '../app/router';
import { DiffView } from '../components/DiffView';
import { EmptyState } from '../components/EmptyState';
import { LogBlock } from '../components/LogBlock';
import { ReadFrame } from '../components/ReadNote';
import { Page, Raw, Section, useResource } from './common';
import { tx } from '../i18n';

const UNAVAILABLE: Record<string, string> = {
  lock_busy: '作业运行中，结束后可读。',
  not_verified: '候选还没有核验通过，暂时没有 diff。',
  no_parent: '这是第一次实施，没有返工前的候选可比。',
};

/** Task and integration diffs take the repository lock; snapshot diffs do not. */
export function DiffPage({ kind, id, against }: { kind: 'task' | 'integration' | 'snapshot'; id: string; against?: 'parent' }) {
  const archive = useArchiveMode();
  const read = useRead<Diff>(`diff/${kind}/${id}/${against ?? ''}`, () => api.diff(kind, id, against), { locking: kind !== 'snapshot' });
  const snapshot = useResource<{ input: unknown }>('snapshot', archive && kind === 'snapshot' ? id : null);
  const title = against ? tx('返工增量') : kind === 'snapshot' ? tx('冻结的审核输入') : tx('累计改动');
  return (
    <Page kicker={`diff · ${kind} ${shortId(id)}`} title={title} aside={kind !== 'snapshot' ? (
      <div className="seg small" role="radiogroup" aria-label={tx('diff 范围')}>
        <Link role="radio" aria-checked={!against} className={!against ? 'on' : ''} href={to('diffs', kind, id)}>{tx('累计')}</Link>
        <Link role="radio" aria-checked={against === 'parent'} className={against === 'parent' ? 'on' : ''} href={`${to('diffs', kind, id)}?against=parent`}>{tx('返工增量')}</Link>
      </div>
    ) : null}>
      <ReadFrame read={read} what="diff">
        {(d) => (
          <>
            <p className="stamp">{d.baseline ? tx('基线 {0}', shortId(d.baseline, 7)) : ''}{d.parent_candidate ? tx(' · 父候选 {0}', shortId(d.parent_candidate, 7)) : ''}{d.candidate ? tx(' → 候选 {0}', shortId(d.candidate, 7)) : ''}</p>
            <DiffView diff={d.diff} emptyNote={<EmptyState compact title={tx('没有可看的 diff')} body={(d.unavailable_code && UNAVAILABLE[d.unavailable_code] ? tx(UNAVAILABLE[d.unavailable_code]!) : undefined) ?? d.unavailable_reason ?? tx('这次读取没有返回 diff。')} />} />
          </>
        )}
      </ReadFrame>
      {snapshot.data?.id === id && snapshot.data.data ? (
        <Section title={tx('冻结记录')}><Raw value={snapshot.data.data.input} label={tx('完整冻结输入')} /></Section>
      ) : null}
    </Page>
  );
}

/** A frozen file from a review snapshot, with the finding's lines marked. */
export function FrozenFilePage({ id, side, path, line, end }: { id: string; side: 'baseline' | 'candidate'; path: string; line: number; end: number }) {
  const read = useRead<FrozenFile>(`file/${id}/${side}/${path}`, () => api.frozenFile(id, side, path), { locking: false });
  useEffect(() => {
    if (!read.data || !line) return;
    document.getElementById(`F${line}`)?.scrollIntoView({ block: 'center' });
  }, [read.data, line]);
  return (
    <Page kicker={tx('冻结文件 · {0} · 快照 {1}', side === 'candidate' ? tx('候选') : tx('基线'), shortId(id))} title={<code className="title-path">{path}</code>}>
      <ReadFrame read={read} what={tx('冻结文件')}>
        {(f) => f.text === null ? <EmptyState compact title={tx('二进制文件')} body={tx('冻结的是二进制内容，不显示。')} /> : (
          <div className="diff-file">
            <div className="diff-body">
              <table className="diff-table">
                <tbody>
                  {f.text.replace(/\n$/, '').split('\n').map((t, i) => (
                    <tr key={i} id={`F${i + 1}`} className={`dl dl-ctx${line && i + 1 >= line && i + 1 <= Math.max(line, end) ? ' hot' : ''}`}>
                      <td className="no">{i + 1}</td><td className="tx">{t}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          </div>
        )}
      </ReadFrame>
    </Page>
  );
}

function joinLogPages(pages: ArtifactPage[]): string {
  const decoder = new TextDecoder('utf-8', { ignoreBOM: true });
  return pages.map((page) => {
    if (page.raw_base64 === undefined) return page.text ?? '';
    const bytes = Uint8Array.from(atob(page.raw_base64), (char) => char.charCodeAt(0));
    return decoder.decode(bytes, { stream: page.next_offset !== null });
  }).join('');
}

/** A log by its registered handle, page by page. Logs of locking records are not read while
 *  a job runs; job logs always are. */
export function LogPage({ id, title, locking }: { id: string; title: string; locking: boolean }) {
  const { active, submitting, ready } = useJobs();
  const [pages, setPages] = useState<ArtifactPage[]>([]);
  const [pageError, setPageError] = useState<ApiError | string | null>(null);
  const [loadingMore, setLoadingMore] = useState(false);
  const limit = 8192;
  const first = useRead<ArtifactPage>(`log/${id}/0`, () => api.artifact(id, 0, limit), { locking });
  const all = first.data && !lockBusy(first.data) ? [first.data, ...pages] : pages;
  const last = all[all.length - 1];
  const held = locking && (!ready || active !== null || submitting !== null);
  const more = async (): Promise<void> => {
    if (!last || last.next_offset === null || held || loadingMore) return;
    const offset = last.next_offset;
    const fetchPage = () => api.artifact(id, offset, limit);
    setPageError(null);
    setLoadingMore(true);
    try {
      const p = await (locking ? readWithLock(fetchPage) : fetchPage());
      if (p === HELD || lockBusy(p)) return;
      setPages((xs) => [...xs, p]);
    } catch (e) {
      setPageError(e instanceof ApiError ? e : String(e));
    } finally {
      setLoadingMore(false);
    }
  };
  const problem = pageError && errorText(pageError);
  const joined: ArtifactPage | null = all.length
    ? { offset: all[0]!.offset, next_offset: last!.next_offset, byte_count: last!.byte_count, sha256: last!.sha256, text: joinLogPages(all), stream: all[0]!.stream }
    : null;
  return (
    <Page kicker={tx('日志 · {0}', shortId(id, 12))} title={title}>
      {problem ? <p className="stale-note">{problem}</p> : null}
      <ReadFrame read={first} what={tx('日志')}>
        {() => (
          <LogBlock title={title} stream={joined?.stream ?? 'stdout'} page={joined}
            readAt={first.readAt} onMore={() => void more()} moreDisabled={held || loadingMore}
            fullDigest={first.data?.raw_base64 !== undefined} />
        )}
      </ReadFrame>
    </Page>
  );
}
