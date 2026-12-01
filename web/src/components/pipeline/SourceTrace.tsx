import { useState } from "react";
import {
  channelLabel,
  HOLD_REASON_LABEL,
  VERDICT_ACTION_LABEL,
  formatDuration,
  type SourceContent,
  type SourceTrace as Trace,
} from "../../lib/pipeline";
import { failureText, pipelineApi } from "../../lib/pipelineApi";
import {
  JobBadge,
  LlmCallTable,
  Mono,
  Notice,
  StageBadge,
  Time,
  VerdictBadge,
  ViewLink,
  type Navigate,
} from "./common";
import { useLoad } from "./useLoad";
import styles from "./pipeline.module.css";

/** One source's path through every stage, with bodies only on request. */
export function SourceTrace({
  id,
  version,
  navigate,
}: {
  id: string;
  version: number;
  navigate: Navigate;
}) {
  const trace = useLoad(
    id,
    (signal) => pipelineApi.source(id, signal),
    version,
    "이 원본을",
  );
  if (!trace.value)
    return trace.error ? (
      <Notice role="alert" onRetry={trace.retry}>
        {trace.error}
      </Notice>
    ) : (
      <p role="status">불러오는 중…</p>
    );
  return (
    <TraceBody
      key={id}
      trace={trace.value}
      stale={trace.error}
      navigate={navigate}
    />
  );
}

function TraceBody({
  trace,
  stale,
  navigate,
}: {
  trace: Trace;
  stale: string | null;
  navigate: Navigate;
}) {
  const { source, review, batch } = trace;
  return (
    <article className={styles.detail} aria-labelledby="detail-title">
      <header className={styles.detailHead}>
        <p className={styles.small}>원본</p>
        <h2 id="detail-title">
          {source.title ?? `제목 없는 ${channelLabel(source.channel)}`}
        </h2>
        <p className={styles.small}>
          {channelLabel(source.channel)} · 수집{" "}
          <Time at={source.captured_at} unknown="시각 모름" /> ·{" "}
          <Mono>{source.source_id}</Mono>
          {source.imported && " · 이전된 기록"}
        </p>
        {stale && (
          <Notice role="alert">최신 정보를 받지 못했습니다: {stale}</Notice>
        )}
      </header>

      {source.imported && (
        <Notice>
          SQLite에서 옮겨 온 기록입니다. 단계 결과만 남아 있고 시작 시각, 작업,
          LLM 호출 기록은 없습니다.
        </Notice>
      )}
      {batch && (
        <Notice>
          이 원본은 묶음 요약으로 처리되었습니다. 대표 원본{" "}
          <ViewLink
            view={{ kind: "source", id: batch.lead_source_id }}
            navigate={navigate}
          >
            <Mono>{batch.lead_source_id}</Mono>
          </ViewLink>
          {batch.llm_call_id !== null && (
            <>
              의 호출 <Mono>#{batch.llm_call_id}</Mono>
            </>
          )}
          에서 원본 {batch.member_source_ids.length}개를 함께 요약했습니다.
        </Notice>
      )}

      <section className={styles.section} aria-labelledby="timeline-title">
        <h3 id="timeline-title">단계 타임라인</h3>
        <div className={styles.tableWrap}>
          <table className={styles.table}>
            <thead>
              <tr>
                <th scope="col">단계</th>
                <th scope="col">시도</th>
                <th scope="col">상태</th>
                <th scope="col">시작</th>
                <th scope="col">종료</th>
                <th scope="col">소요</th>
                <th scope="col">오류</th>
                <th scope="col">작업</th>
              </tr>
            </thead>
            <tbody>
              {trace.stages.flatMap((stage) =>
                stage.attempts.length
                  ? stage.attempts.map((attempt, i) => (
                      <tr key={`${stage.key}:${attempt.attempt}`}>
                        {i === 0 && (
                          <th scope="row" rowSpan={stage.attempts.length}>
                            {stage.label}
                          </th>
                        )}
                        <td className={styles.num}>{attempt.attempt}차</td>
                        <td>
                          <StageBadge state={attempt.state} />
                        </td>
                        <td>
                          <Time at={attempt.started_at} />
                        </td>
                        <td>
                          <Time at={attempt.finished_at} />
                        </td>
                        <td className={styles.num}>
                          {formatDuration(attempt.duration_ms)}
                        </td>
                        <td>
                          {attempt.error_code ? (
                            <Mono>{attempt.error_code}</Mono>
                          ) : (
                            "—"
                          )}
                        </td>
                        <td>
                          {attempt.job_id !== null ? (
                            <Mono>#{attempt.job_id}</Mono>
                          ) : (
                            "—"
                          )}
                        </td>
                      </tr>
                    ))
                  : [
                      <tr key={stage.key}>
                        <th scope="row">{stage.label}</th>
                        <td colSpan={7}>
                          <StageBadge state={stage.state} />
                        </td>
                      </tr>,
                    ],
              )}
            </tbody>
          </table>
        </div>
      </section>

      <section className={styles.section} aria-labelledby="jobs-title">
        <h3 id="jobs-title">작업</h3>
        {trace.jobs.length ? (
          <div className={styles.tableWrap}>
            <table className={styles.table}>
              <thead>
                <tr>
                  <th scope="col">작업</th>
                  <th scope="col">종류</th>
                  <th scope="col">상태</th>
                  <th scope="col">시도</th>
                  <th scope="col">오류</th>
                  <th scope="col">생성</th>
                  <th scope="col">실행 예정</th>
                  <th scope="col">종료</th>
                </tr>
              </thead>
              <tbody>
                {trace.jobs.map((job) => (
                  <tr key={job.id}>
                    <td>
                      <Mono>#{job.id}</Mono>
                    </td>
                    <td>
                      <Mono>{job.kind}</Mono>{" "}
                      <span className={styles.muted}>{job.lane}</span>
                    </td>
                    <td>
                      <JobBadge state={job.state} />
                      {job.hold_reason && (
                        <span className={styles.muted}>
                          {" "}
                          {HOLD_REASON_LABEL[job.hold_reason]}
                        </span>
                      )}
                    </td>
                    <td className={styles.num}>
                      {job.attempts}/{job.max_attempts}
                    </td>
                    <td>
                      {job.error_type ? <Mono>{job.error_type}</Mono> : "—"}
                    </td>
                    <td>
                      <Time at={job.created_at} />
                    </td>
                    <td>
                      <Time at={job.run_after} />
                    </td>
                    <td>
                      <Time at={job.finished_at} />
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        ) : (
          <p className={styles.muted}>
            {source.imported
              ? "이전된 기록이라 작업 기록이 없습니다."
              : "아직 작업이 없습니다."}
          </p>
        )}
      </section>

      <section className={styles.section} aria-labelledby="calls-title">
        <h3 id="calls-title">LLM 호출</h3>
        <LlmCallTable
          calls={trace.llm_calls}
          navigate={navigate}
          caption="이 원본의 LLM 호출"
          empty={
            source.imported
              ? "이전된 기록이라 LLM 호출 기록이 없습니다."
              : batch
                ? "요약은 대표 원본의 묶음 호출에 기록되어 있습니다."
                : "LLM 호출이 없습니다."
          }
        />
      </section>

      <section className={styles.section} aria-labelledby="review-title">
        <h3 id="review-title">검토와 Verdict</h3>
        {review ? (
          <>
            <p className={styles.small}>
              <Mono>{review.package_id}</Mono> ·{" "}
              {review.open ? "판정을 기다리는 중" : "판정 끝남"}
            </p>
            <ol className={styles.revisions}>
              {review.revisions.map((revision) => (
                <li key={revision.revision}>
                  <b>revision {revision.revision}</b>{" "}
                  <span className={styles.muted}>
                    작성 <Time at={revision.created_at} unknown="시각 모름" />
                  </span>
                  {revision.verdict ? (
                    <p className={styles.itemMeta}>
                      <span>
                        {VERDICT_ACTION_LABEL[revision.verdict.action]}
                      </span>
                      <VerdictBadge state={revision.verdict.state} />
                      <span>
                        접수{" "}
                        <Time
                          at={revision.verdict.received_at}
                          unknown="시각 모름"
                        />
                      </span>
                      {revision.verdict.applied_at && (
                        <span>
                          반영 <Time at={revision.verdict.applied_at} />
                        </span>
                      )}
                      {revision.verdict.edited && <span>본문 고침</span>}
                      {revision.verdict.has_feedback && (
                        <span>피드백 있음</span>
                      )}
                      {revision.verdict.answer_count > 0 && (
                        <span>답변 {revision.verdict.answer_count}개</span>
                      )}
                    </p>
                  ) : (
                    <p className={styles.muted}>판정 대기</p>
                  )}
                </li>
              ))}
            </ol>
          </>
        ) : (
          <p className={styles.muted}>아직 검토 문서가 없습니다.</p>
        )}
      </section>

      <section className={styles.section} aria-labelledby="out-title">
        <h3 id="out-title">이 원본에서 나온 Thread와 Wiki 페이지</h3>
        {trace.threads.length || trace.pages.length ? (
          <ul className={styles.threads}>
            {trace.threads.map((ref) => (
              <li key={ref.thread_id}>
                <ViewLink
                  view={{ kind: "thread", id: ref.thread_id }}
                  navigate={navigate}
                  className={styles.item}
                >
                  <span className={styles.itemTitle}>
                    {ref.kind} <Mono>#{ref.seq}</Mono>
                  </span>
                  <span className={styles.itemMeta}>
                    기록 <Time at={ref.recorded_at} />
                  </span>
                </ViewLink>
              </li>
            ))}
            {trace.pages.map((page) => (
              <li key={page.path} className={styles.item}>
                <span className={styles.itemTitle}>Wiki · {page.title}</span>
                <span className={styles.itemMeta}>
                  <Mono>{page.path}</Mono>
                </span>
              </li>
            ))}
          </ul>
        ) : (
          <p className={styles.muted}>아직 나온 Thread가 없습니다.</p>
        )}
      </section>

      <ContentPanel sourceId={source.source_id} />
    </article>
  );
}

/** Bodies are fetched with the session token only after "원문 보기". */
function ContentPanel({ sourceId }: { sourceId: string }) {
  const [state, setState] = useState<
    | { kind: "closed" }
    | { kind: "loading" }
    | { kind: "open"; content: SourceContent }
    | { kind: "error"; message: string }
  >({ kind: "closed" });
  const open = () => {
    setState({ kind: "loading" });
    pipelineApi.content(sourceId).then(
      (content) => setState({ kind: "open", content }),
      (error: unknown) =>
        setState({ kind: "error", message: failureText(error, "원문을") }),
    );
  };
  return (
    <section className={styles.section} aria-labelledby="content-title">
      <div className={styles.sectionHead}>
        <h3 id="content-title">원문</h3>
        {state.kind === "open" ? (
          <button
            type="button"
            className={styles.more}
            onClick={() => setState({ kind: "closed" })}
          >
            원문 닫기
          </button>
        ) : (
          <button
            type="button"
            className={styles.more}
            onClick={open}
            disabled={state.kind === "loading"}
          >
            {state.kind === "loading" ? "불러오는 중…" : "원문 보기"}
          </button>
        )}
      </div>
      {state.kind === "closed" && (
        <p className={styles.muted}>
          원문, Script, 요약 초안과 판정 내용은 누를 때만 불러옵니다.
        </p>
      )}
      {state.kind === "error" && (
        <Notice role="alert" onRetry={open}>
          {state.message}
        </Notice>
      )}
      {state.kind === "open" && <ContentBody content={state.content} />}
    </section>
  );
}

function Body({ title, text }: { title: string; text: string | null }) {
  return (
    <div className={styles.body}>
      <h4>{title}</h4>
      {text ? <pre>{text}</pre> : <p className={styles.muted}>없음</p>}
    </div>
  );
}

function ContentBody({ content }: { content: SourceContent }) {
  return (
    <div className={styles.bodies}>
      <Body title="원문" text={content.source_text} />
      <Body title="Script" text={content.script} />
      {content.revisions.map((revision) => (
        <div key={revision.revision} className={styles.body}>
          <h4>revision {revision.revision} 초안</h4>
          <pre>{revision.draft_body}</pre>
          {revision.verdict && (
            <dl className={styles.facts}>
              <dt>판정</dt>
              <dd>{VERDICT_ACTION_LABEL[revision.verdict.action]}</dd>
              {revision.verdict.edited_body && (
                <>
                  <dt>고친 본문</dt>
                  <dd>
                    <pre>{revision.verdict.edited_body}</pre>
                  </dd>
                </>
              )}
              {revision.verdict.answers.length > 0 && (
                <>
                  <dt>답변</dt>
                  <dd>{revision.verdict.answers.join(" / ")}</dd>
                </>
              )}
              {revision.verdict.feedback && (
                <>
                  <dt>피드백</dt>
                  <dd>{revision.verdict.feedback}</dd>
                </>
              )}
            </dl>
          )}
        </div>
      ))}
      <Body title="승인된 본문" text={content.approved_body} />
    </div>
  );
}
