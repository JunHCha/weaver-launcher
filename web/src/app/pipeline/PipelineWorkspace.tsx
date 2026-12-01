"use client";
import { useCallback, useEffect, useRef, useState } from "react";
import { AppShell } from "../../components/AppShell";
import {
  Notice,
  ViewLink,
  Time,
  type Navigate,
} from "../../components/pipeline/common";
import {
  PipelineScreen,
  StatusStrip,
} from "../../components/pipeline/PipelineScreen";
import { PromptDetail } from "../../components/pipeline/PromptDetail";
import { SourceTrace } from "../../components/pipeline/SourceTrace";
import { ThreadLineage } from "../../components/pipeline/ThreadLineage";
import { useLoad } from "../../components/pipeline/useLoad";
import styles from "../../components/pipeline/pipeline.module.css";
import { usePipelineEvents } from "../../hooks/events";
import {
  BOARD_LIMIT,
  boardRequests,
  verdictRequests,
  type Board,
  type PipelineSummary,
  type PipelineView,
  type VerdictLanes,
} from "../../lib/pipeline";
import { pipelineApi } from "../../lib/pipelineApi";

/** Summary, the open view and the event stream; details open by query. */
export function PipelineWorkspace({
  view,
  navigate,
}: {
  view: PipelineView;
  navigate: Navigate;
}) {
  const [version, setVersion] = useState({ any: 0, full: 0 });
  const refresh = useCallback(
    (full: boolean) =>
      setVersion((v) => ({ any: v.any + 1, full: v.full + (full ? 1 : 0) })),
    [],
  );
  const stream = usePipelineEvents(refresh);
  const summary = useLoad("summary", pipelineApi.summary, version.any);
  const heading = useRef<HTMLHeadingElement>(null);
  const viewKey = view.kind === "overview" ? "overview" : view.kind + view.id;
  const first = useRef(true);
  useEffect(() => {
    if (first.current) first.current = false;
    else heading.current?.focus();
  }, [viewKey]);
  return (
    <div className={styles.workspace}>
      <AppShell
        screen="pipeline"
        count={summary.value?.threads_total ?? 0}
        waiting={summary.value?.flows.reviews_open ?? 0}
      >
        <section className={styles.screen} aria-labelledby="pipeline-title">
          <header className={styles.head}>
            {view.kind !== "overview" && (
              <ViewLink
                view={{ kind: "overview" }}
                navigate={navigate}
                className={styles.back}
              >
                ← 파이프라인 전체
              </ViewLink>
            )}
            <h1 id="pipeline-title" ref={heading} tabIndex={-1}>
              파이프라인
            </h1>
            <p className={styles.lede}>
              원본이 수집부터 Wiki 반영까지 흐르는 과정
              {summary.value && (
                <>
                  {" "}
                  · 기준 <Time at={summary.value.generated_at} />
                </>
              )}
            </p>
          </header>
          {summary.value ? (
            <StatusStrip summary={summary.value} stream={stream} />
          ) : summary.error ? (
            <Notice role="alert" onRetry={summary.retry}>
              {summary.error}
            </Notice>
          ) : (
            <p role="status" className={styles.pad}>
              불러오는 중…
            </p>
          )}
          {summary.value && summary.error && (
            <Notice role="alert">
              최신 현황을 받지 못했습니다: {summary.error}
            </Notice>
          )}
          <div className={styles.content}>
            {view.kind === "overview" ? (
              summary.value && (
                <Overview
                  summary={summary.value}
                  version={version}
                  navigate={navigate}
                />
              )
            ) : view.kind === "source" ? (
              <SourceTrace
                id={view.id}
                version={version.any}
                navigate={navigate}
              />
            ) : view.kind === "thread" ? (
              <ThreadLineage
                id={view.id}
                version={version.any}
                navigate={navigate}
              />
            ) : (
              <PromptDetail
                id={view.id}
                version={version.any}
                navigate={navigate}
              />
            )}
          </div>
        </section>
      </AppShell>
    </div>
  );
}

function Overview({
  summary,
  version,
  navigate,
}: {
  summary: PipelineSummary;
  version: { any: number; full: number };
  navigate: Navigate;
}) {
  // Each stage's stopped and moving sources, and each Verdict lane, are asked
  // for with the server's filters, so an old stopped item is never pushed off
  // a page by newer ones; the counts say how many match in all.
  const requests = boardRequests(summary.stages);
  const board = useLoad(
    "board",
    async (signal) => {
      const pages = await Promise.all(
        requests.map((r) =>
          pipelineApi.sources(
            { stage: r.stage, state: r.states, limit: BOARD_LIMIT },
            signal,
          ),
        ),
      );
      const result: Board = {};
      requests.forEach((r, i) => {
        (result[r.stage] ??= {})[r.group] = {
          rows: pages[i].items,
          total: pages[i].total,
        };
      });
      return result;
    },
    `${version.any}:${requests.map((r) => r.stage + r.group).join()}`,
    "원본 목록을",
  );
  const lanes = verdictRequests(summary.flows.verdicts);
  const verdicts = useLoad(
    "verdicts",
    async (signal) => {
      const pages = await Promise.all(
        lanes.map((state) =>
          pipelineApi.verdicts({ state, limit: BOARD_LIMIT }, signal),
        ),
      );
      const result: VerdictLanes = {};
      lanes.forEach((state, i) => {
        result[state] = { rows: pages[i].items, total: pages[i].total };
      });
      return result;
    },
    `${version.any}:${lanes.join()}`,
    "Verdict 목록을",
  );
  const prompts = useLoad(
    "prompts",
    pipelineApi.prompts,
    version.full,
    "프롬프트 목록을",
  );
  return (
    <PipelineScreen
      summary={summary}
      board={{ value: board.value, error: board.error }}
      verdicts={{ value: verdicts.value, error: verdicts.error }}
      prompts={{ value: prompts.value?.items ?? null, error: prompts.error }}
      navigate={navigate}
    />
  );
}
