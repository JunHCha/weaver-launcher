import type { StreamMode } from "../../hooks/events";
import {
  GROUP_LABEL,
  HOLD_REASONS,
  HOLD_REASON_LABEL,
  STAGE_STATES,
  STAGE_STATE_LABEL,
  flowingByStage,
  groupStages,
  stageTotals,
  wikiStateOf,
  type PipelineSummary,
  type PromptRow,
  type SourceRow,
  type VerdictRow,
} from "../../lib/pipeline";
import { Badge, Mono, Notice, Time, ViewLink, type Navigate } from "./common";
import { PromptTable } from "./PromptTable";
import { StageColumn } from "./StageColumn";
import { VerdictList } from "./VerdictList";
import styles from "./pipeline.module.css";

export interface Loaded<T> {
  value: T | null;
  error: string | null;
}

const STREAM_TEXT: Record<StreamMode, string> = {
  connecting: "실시간 연결 중",
  live: "실시간 갱신 중",
  polling: "실시간 연결이 끊겨 15초마다 다시 조회 중",
  paused: "탭이 숨겨져 갱신을 멈춤",
};

export function StatusStrip({
  summary,
  stream,
}: {
  summary: PipelineSummary;
  stream: StreamMode;
}) {
  const { gate, worker, jobs } = summary;
  const held = HOLD_REASONS.filter((r) => jobs.held_by_reason[r] > 0)
    .map((r) => `${HOLD_REASON_LABEL[r]} ${jobs.held_by_reason[r]}`)
    .join(", ");
  return (
    <ul className={styles.strip} aria-label="실행 상태">
      <li>
        {gate.state === "open" ? (
          <Badge tone="ok">LLM 게이트 열림</Badge>
        ) : (
          <Badge tone="stop">LLM 게이트 닫힘</Badge>
        )}
        {gate.reason_code && <Mono>{gate.reason_code}</Mono>}
        {gate.resume_at && (
          <span>
            재개 예정 <Time at={gate.resume_at} />
          </span>
        )}
      </li>
      <li>
        {worker.state === "running" ? (
          <Badge tone="run">worker 실행 중</Badge>
        ) : (
          <Badge tone="fail">worker 멈춤</Badge>
        )}
        <span>작업 {worker.running_jobs}개 처리 중</span>
        {worker.state !== "running" && (
          <span>
            마지막 확인 <Time at={worker.last_seen_at} />
          </span>
        )}
      </li>
      <li>
        <span>
          작업 대기 {jobs.queued} · 실행 {jobs.running} · 보류 {jobs.held}
          {held && ` (${held})`} · 24시간 실패 {jobs.failed_24h}
        </span>
      </li>
      <li className={styles.stream} data-mode={stream}>
        {STREAM_TEXT[stream]}
      </li>
    </ul>
  );
}

/** First screen: the whole pipeline, what each pipe runs, and what moves in it. */
export function PipelineScreen({
  summary,
  sources,
  moreSources,
  verdicts,
  prompts,
  navigate,
}: {
  summary: PipelineSummary;
  sources: Loaded<{
    items: SourceRow[];
    /** More sources exist and one wider request can bring them. */
    more: boolean;
    /** More exist beyond the widest request (200). */
    capped: boolean;
  }>;
  moreSources: () => void;
  verdicts: Loaded<VerdictRow[]>;
  prompts: Loaded<PromptRow[]>;
  navigate: Navigate;
}) {
  const rows = sources.value?.items ?? [];
  const flowing = flowingByStage(rows);
  const totals = stageTotals(summary.stages);
  const nothing = STAGE_STATES.every((s) => totals[s] === 0);
  return (
    <>
      <section className={styles.section} aria-labelledby="board-title">
        <div className={styles.sectionHead}>
          <h2 id="board-title">단계별 현황</h2>
          <p className={styles.small}>
            {STAGE_STATES.map(
              (s) => `${STAGE_STATE_LABEL[s]} ${totals[s]}`,
            ).join(" · ")}
          </p>
        </div>
        {nothing && (
          <Notice>
            아직 수집된 원본이 없습니다. 폰이나 수집기에서 원본이 들어오면
            여기에 단계별로 나타납니다.
          </Notice>
        )}
        <div className={styles.board}>
          {groupStages(summary.stages).map(({ group, stages }) => (
            <section
              key={group}
              className={styles.group}
              aria-labelledby={`group-${group}`}
            >
              <h3 id={`group-${group}`} className={styles.groupHead}>
                {GROUP_LABEL[group]}
              </h3>
              <div className={styles.groupCols}>
                {stages.map((stage) => (
                  <StageColumn
                    key={stage.key}
                    stage={stage}
                    flowing={flowing[stage.key]}
                    navigate={navigate}
                  />
                ))}
              </div>
            </section>
          ))}
        </div>
        {sources.error ? (
          <Notice role="alert">원본 목록: {sources.error}</Notice>
        ) : sources.value?.more ? (
          <button type="button" className={styles.more} onClick={moreSources}>
            원본 더 불러오기
          </button>
        ) : (
          sources.value?.capped && (
            <p className={styles.small}>
              최근 원본 200건까지만 단계 아래에 보여 줍니다.
            </p>
          )
        )}
      </section>

      <section className={styles.section} aria-labelledby="verdict-title">
        <div className={styles.sectionHead}>
          <h2 id="verdict-title">Verdict 위치</h2>
          <p className={styles.small}>
            미결 검토 {summary.flows.reviews_open}건 · 판정이 Fabric에
            반영되기까지
          </p>
        </div>
        {verdicts.error ? (
          <Notice role="alert">Verdict 목록: {verdicts.error}</Notice>
        ) : (
          <VerdictList
            rows={verdicts.value ?? []}
            counts={summary.flows.verdicts}
            navigate={navigate}
          />
        )}
      </section>

      <section className={styles.section} aria-labelledby="threads-title">
        <div className={styles.sectionHead}>
          <h2 id="threads-title">최근 Thread</h2>
          <p className={styles.small}>기록됨 → Wiki 반영됨</p>
        </div>
        {summary.recent_threads.length ? (
          <ul className={styles.threads}>
            {summary.recent_threads.map((ref) => {
              const wiki = wikiStateOf(ref, rows);
              return (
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
                      <Badge tone="ok">기록됨</Badge>
                      <span aria-hidden="true">→</span>
                      {wiki === "done" ? (
                        <Badge tone="ok">Wiki 반영됨</Badge>
                      ) : wiki ? (
                        <Badge tone={wiki === "failed" ? "fail" : "wait"}>
                          Wiki {STAGE_STATE_LABEL[wiki]}
                        </Badge>
                      ) : wiki === null ? (
                        <span className={styles.muted}>Wiki 반영 전</span>
                      ) : (
                        <span className={styles.muted}>Wiki 상태 모름</span>
                      )}
                      <Time at={ref.recorded_at} />
                    </span>
                  </ViewLink>
                </li>
              );
            })}
          </ul>
        ) : (
          <p className={styles.muted}>아직 기록된 Thread가 없습니다.</p>
        )}
      </section>

      <section className={styles.section} aria-labelledby="prompts-title">
        <div className={styles.sectionHead}>
          <h2 id="prompts-title">프롬프트</h2>
          <p className={styles.small}>
            각 단계가 쓰는 프롬프트와 코드 위치, 붙는 입력
          </p>
        </div>
        {prompts.error ? (
          <Notice role="alert">프롬프트 목록: {prompts.error}</Notice>
        ) : prompts.value ? (
          <PromptTable
            rows={prompts.value}
            stages={summary.stages}
            navigate={navigate}
          />
        ) : (
          <p role="status">불러오는 중…</p>
        )}
      </section>
    </>
  );
}
