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
import { api } from "../../lib/api";
import type { PipelineSummary, PipelineView } from "../../lib/pipeline";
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
  const threads = useThreadCount();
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
        count={threads}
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

/** Fabric's Thread count for the rail, read once (the summary has no total). */
function useThreadCount() {
  const [count, setCount] = useState(0);
  useEffect(() => {
    const controller = new AbortController();
    api.threads(controller.signal).then(
      (rows) => setCount(rows.length),
      () => undefined,
    );
    return () => controller.abort();
  }, []);
  return count;
}

const PAGE = 50;
const PAGE_MAX = 200;

function Overview({
  summary,
  version,
  navigate,
}: {
  summary: PipelineSummary;
  version: { any: number; full: number };
  navigate: Navigate;
}) {
  // "더 불러오기" widens one request (up to the API's 200) instead of
  // appending cursor pages, so a refresh after an event keeps what is shown.
  const [limit, setLimit] = useState(PAGE);
  const list = useLoad(
    "sources",
    (signal) => pipelineApi.sources(limit === PAGE ? {} : { limit }, signal),
    `${version.any}:${limit}`,
    "원본 목록을",
  );
  const verdicts = useLoad(
    "verdicts",
    (signal) => pipelineApi.verdicts({}, signal),
    version.any,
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
      sources={{
        value: list.value && {
          items: list.value.items,
          more: list.value.next_cursor !== null && limit < PAGE_MAX,
          capped: list.value.next_cursor !== null && limit >= PAGE_MAX,
        },
        error: list.error,
      }}
      moreSources={() => setLimit((n) => Math.min(n + PAGE, PAGE_MAX))}
      verdicts={{ value: verdicts.value?.items ?? null, error: verdicts.error }}
      prompts={{ value: prompts.value?.items ?? null, error: prompts.error }}
      navigate={navigate}
    />
  );
}
