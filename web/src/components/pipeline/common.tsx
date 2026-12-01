import type { CSSProperties, MouseEvent, ReactNode } from "react";
import { mdhm } from "../../lib/presentation";
import {
  JOB_STATE_LABEL,
  STAGE_STATE_LABEL,
  VERDICT_STATE_LABEL,
  formatDuration,
  shortHash,
  viewHref,
  type JobState,
  type LlmCallRow,
  type PipelineView,
  type StageKey,
  type StageState,
  type VerdictState,
} from "../../lib/pipeline";
import styles from "./pipeline.module.css";

export type Navigate = (view: PipelineView) => void;

/** A real link (new tab, copy) that opens views in place on a plain click. */
export function ViewLink({
  view,
  navigate,
  className,
  label,
  style,
  children,
}: {
  view: PipelineView;
  navigate: Navigate;
  className?: string;
  label?: string;
  style?: CSSProperties;
  children: ReactNode;
}) {
  const open = (event: MouseEvent<HTMLAnchorElement>) => {
    if (
      event.button !== 0 ||
      event.metaKey ||
      event.ctrlKey ||
      event.shiftKey ||
      event.altKey
    )
      return;
    event.preventDefault();
    navigate(view);
  };
  return (
    <a
      href={viewHref(view)}
      className={className}
      aria-label={label}
      style={style}
      onClick={open}
    >
      {children}
    </a>
  );
}

type Tone = "wait" | "run" | "ok" | "fail" | "stop";

const STAGE_TONE: Record<StageState, Tone> = {
  waiting: "wait",
  running: "run",
  done: "ok",
  failed: "fail",
  held: "stop",
};
const VERDICT_TONE: Record<VerdictState, Tone> = {
  received: "wait",
  applying: "run",
  held: "stop",
  stopped: "fail",
  applied: "ok",
};
const JOB_TONE: Record<JobState, Tone> = {
  queued: "wait",
  running: "run",
  succeeded: "ok",
  failed: "fail",
  held: "stop",
};

/** A coloured dot always paired with its text label. */
export function Badge({ tone, children }: { tone: Tone; children: ReactNode }) {
  return (
    <span className={styles.badge} data-tone={tone}>
      {children}
    </span>
  );
}

export function StageBadge({ state }: { state: StageState | null }) {
  return state ? (
    <Badge tone={STAGE_TONE[state]}>{STAGE_STATE_LABEL[state]}</Badge>
  ) : (
    <span className={styles.muted}>실행 전</span>
  );
}

export function VerdictBadge({ state }: { state: VerdictState }) {
  return <Badge tone={VERDICT_TONE[state]}>{VERDICT_STATE_LABEL[state]}</Badge>;
}

export function JobBadge({ state }: { state: JobState }) {
  return <Badge tone={JOB_TONE[state]}>{JOB_STATE_LABEL[state]}</Badge>;
}

/** A time, or `unknown` (default "—") where the server keeps none. */
export function Time({
  at,
  unknown = "—",
}: {
  at: string | null;
  unknown?: string;
}) {
  return at ? (
    <time dateTime={at} title={at}>
      {mdhm(at)}
    </time>
  ) : (
    <span className={styles.muted}>{unknown}</span>
  );
}

export function Mono({ children }: { children: ReactNode }) {
  return <span className="mono">{children}</span>;
}

export function Notice({
  role = "status",
  children,
  onRetry,
}: {
  role?: "status" | "alert";
  children: ReactNode;
  onRetry?: () => void;
}) {
  return (
    <div className={styles.notice} role={role}>
      {children}
      {onRetry && (
        <button type="button" onClick={onRetry}>
          다시 시도
        </button>
      )}
    </div>
  );
}

const STAGE_SHORT: Record<StageKey, string> = {
  collect: "수집",
  interpret: "해석",
  summarize: "요약",
  review: "검토",
  approve: "승인",
  fabric: "Fabric 기록",
  wiki: "Wiki 반영",
};

const OUTCOME_TONE: Record<string, Tone> = {
  succeeded: "ok",
  pending: "run",
  failed: "fail",
  timeout: "fail",
  rate_limited: "stop",
  usage_limited: "stop",
};

export function LlmCallTable({
  calls,
  navigate,
  empty,
  caption,
}: {
  calls: LlmCallRow[];
  navigate: Navigate;
  empty: string;
  caption: string;
}) {
  if (!calls.length) return <p className={styles.muted}>{empty}</p>;
  return (
    <div className={styles.tableWrap}>
      <table className={styles.table}>
        <caption className={styles.srOnly}>{caption}</caption>
        <thead>
          <tr>
            <th scope="col">호출</th>
            <th scope="col">단계</th>
            <th scope="col">purpose</th>
            <th scope="col">백엔드 · 모델</th>
            <th scope="col">프롬프트 버전</th>
            <th scope="col">토큰 (입력/출력)</th>
            <th scope="col">시간</th>
            <th scope="col">결과</th>
            <th scope="col">시작</th>
          </tr>
        </thead>
        <tbody>
          {calls.map((call) => (
            <tr key={call.id}>
              <td>
                <Mono>#{call.id}</Mono>
              </td>
              <td>{call.stage ? STAGE_SHORT[call.stage] : "—"}</td>
              <td>
                <Mono>{call.purpose}</Mono>
              </td>
              <td>
                {call.backend}
                {call.model && (
                  <span className={styles.muted}> · {call.model}</span>
                )}
              </td>
              <td>
                {call.prompt_id ? (
                  <ViewLink
                    view={{ kind: "prompt", id: call.prompt_id }}
                    navigate={navigate}
                  >
                    <Mono>{call.prompt_id}</Mono>
                  </ViewLink>
                ) : (
                  <span className={styles.muted}>프롬프트 없음</span>
                )}
                {call.prompt_version && (
                  <>
                    {" "}
                    <Mono>@{shortHash(call.prompt_version)}</Mono>
                  </>
                )}
                {call.prompt_current === false && (
                  <>
                    {" "}
                    <Badge tone="stop">옛 버전</Badge>
                  </>
                )}
              </td>
              <td className={styles.num}>
                {call.input_tokens ?? "—"} / {call.output_tokens ?? "—"}
              </td>
              <td className={styles.num}>{formatDuration(call.duration_ms)}</td>
              <td>
                <Badge tone={OUTCOME_TONE[call.outcome] ?? "stop"}>
                  {call.outcome}
                </Badge>
              </td>
              <td>
                <Time at={call.started_at} />
              </td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}
