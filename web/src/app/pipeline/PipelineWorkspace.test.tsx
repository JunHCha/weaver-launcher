// The pipeline view answers "where is everything now": the first screen shows
// every pipe with its jobs, prompts and five counts, where sources, Verdicts
// and Threads are (stopped ones asked for on their own, so a busy pipeline
// never hides them, and a list says when it shows only its newest part); a
// click opens a source's trace, a Thread's lineage or a prompt; source bodies
// load only on "원문 보기"; events reload once per burst, a slow server still
// gets to answer while events keep coming, and a refused stream falls back to
// polling; imported history (no LLM calls, no times) and a server without the
// API still render. fetch and EventSource are the only doubles; responses are
// the server-generated examples (filtered like the server for list queries).
import { act, fireEvent, render, screen, within } from "@testing-library/react";
import { useState } from "react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { POLL_MS } from "../../hooks/events";
import type { PipelineView } from "../../lib/pipeline";
import {
  promptDetail,
  prompts,
  sourceContent,
  sourceTrace,
  sourceTraceImported,
  sources,
  sourcesLastPage,
  summary,
  threadLineage,
  threadLineageHumanEdit,
  threadLineageImported,
  verdicts,
} from "../../test/fixtures/pipeline";
import {
  FakeEventSource,
  calledPaths,
  stubFetch,
  type Route,
} from "../../test/pipelineDoubles";
import { PipelineWorkspace } from "./PipelineWorkspace";

const SOURCE = "src_01JF0000000000000000000001";
const IMPORTED = "src_01JF0000000000000000000009";
const THREAD = threadLineage.thread.thread_id;
const IMPORTED_THREAD = threadLineageImported.thread.thread_id;
const ALL_SOURCES = [...sources.items, ...sourcesLastPage.items];

/** A list query answered like the server: filter on `current`, then a page. */
function filtered(url: string): unknown {
  const { pathname, searchParams } = new URL(url, "http://local");
  const states = searchParams.getAll("state");
  const stage = searchParams.get("stage");
  const limit = Number(searchParams.get("limit") ?? 50);
  const page = <T,>(rows: T[]) => ({
    items: rows.slice(0, limit),
    next_cursor: rows.length > limit ? "cur_next" : null,
    total: rows.length,
  });
  if (pathname === "/api/pipeline/sources")
    return page(
      ALL_SOURCES.filter(
        (r) =>
          r.current &&
          (!stage || r.current.stage === stage) &&
          (!states.length || states.includes(r.current.state)),
      ),
    );
  if (pathname === "/api/pipeline/verdicts")
    return page(
      verdicts.items.filter((v) => !states.length || states.includes(v.state)),
    );
  return undefined;
}

const stub = (extra: Record<string, Route> = {}) =>
  stubFetch({ ...routes(), ...extra }, filtered);

const routes = (): Record<string, Route> => ({
  "/api/pipeline/summary": summary,
  "/api/pipeline/prompts": prompts,
  [`/api/pipeline/sources/${SOURCE}`]: sourceTrace,
  [`/api/pipeline/sources/${IMPORTED}`]: sourceTraceImported,
  [`/api/pipeline/threads/${THREAD}`]: threadLineage,
  [`/api/pipeline/threads/${IMPORTED_THREAD}`]: threadLineageImported,
  "/api/pipeline/prompts/loom.approve": promptDetail,
  "/api/session": { token: "synthetic-token" },
  [`/api/pipeline/sources/${SOURCE}/content`]: (init?: RequestInit) =>
    new Headers(init?.headers).get("X-Weaver-Token") === "synthetic-token" &&
    init?.cache === "no-store"
      ? sourceContent
      : 403,
});

beforeEach(() => {
  vi.useFakeTimers();
  FakeEventSource.install();
  vi.spyOn(document, "hidden", "get").mockReturnValue(false);
});
afterEach(() => {
  vi.useRealTimers();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

function Harness({ start }: { start: PipelineView }) {
  const [view, setView] = useState(start);
  return <PipelineWorkspace view={view} navigate={setView} />;
}

async function show(start: PipelineView = { kind: "overview" }) {
  const view = render(<Harness start={start} />);
  await settle();
  return view;
}

const settle = () => act(() => vi.advanceTimersByTimeAsync(0));

it("shows every pipe with its jobs, prompts and five counts", async () => {
  await show();
  const board = screen.getByRole("region", { name: "단계별 현황" });
  for (const group of ["Spinner", "Loom", "Fabric", "Wiki"])
    expect(within(board).getByRole("heading", { name: group })).toBeVisible();
  const summarize = within(board).getByRole("region", { name: "요약" });
  expect(within(summarize).getByText("source.summarize")).toBeVisible();
  expect(
    within(summarize).getByRole("link", { name: "loom.summary.call" }),
  ).toHaveAttribute("href", "/pipeline?prompt=loom.summary.call");
  expect(within(summarize).getByLabelText("대기 1건")).toBeVisible();
  expect(within(summarize).getByLabelText("완료 8건")).toBeVisible();
  expect(within(summarize).getByLabelText("실패 1건")).toBeVisible();
  const collect = within(board).getByRole("region", { name: "수집" });
  expect(within(collect).getByText("LLM을 쓰지 않음")).toBeVisible();
  // The source failing in summarize sits under that pipe with its error code.
  const failing = within(summarize).getByRole("link", {
    name: /신규 협력사 견적 비교/,
  });
  expect(within(failing).getByText("schema_mismatch")).toBeVisible();
  expect(within(failing).getByText("실패")).toBeVisible();
  // Gate, worker and the prompt table.
  expect(screen.getByText("LLM 게이트 열림")).toBeVisible();
  expect(screen.getByText("worker 실행 중")).toBeVisible();
  const table = screen.getByRole("table", { name: "단계별 프롬프트" });
  expect(within(table).getAllByRole("row")).toHaveLength(
    prompts.items.length + 1,
  );
});

it("shows where each Verdict and recent Thread is", async () => {
  await show();
  const lanes = screen.getByRole("region", { name: "Verdict 위치" });
  const held = within(lanes).getByRole("region", { name: /^보류/ });
  expect(within(held).getByText("보안 교육 안내")).toBeVisible();
  expect(within(held).getByText("정책 보류")).toBeVisible();
  const received = within(lanes).getByRole("region", { name: /^접수됨/ });
  expect(within(received).getByText("월말 정산 확인")).toBeVisible();
  const applied = within(lanes).getByRole("region", { name: /^반영됨/ });
  expect(within(applied).getAllByRole("link")).toHaveLength(3);

  // A Verdict taken in on the web keeps no time and says so.
  const rejected = within(applied).getByRole("link", { name: /외부 행사/ });
  expect(within(rejected).getByText("시각 모름")).toBeVisible();

  const recent = screen.getByRole("region", { name: "최근 Thread" });
  const schedule = within(recent).getByRole("link", { name: /일정 #43/ });
  expect(within(schedule).getByText("기록됨")).toBeVisible();
  expect(within(schedule).getByText("Wiki 반영됨")).toBeVisible();
  const rejection = within(recent).getByRole("link", { name: /거절 #46/ });
  expect(within(rejection).getByText("Wiki 반영 전")).toBeVisible();
});

it("asks for stopped items on their own and says when a list is cut", async () => {
  const fetch = stub({
    "/api/pipeline/sources?stage=summarize&state=failed&state=held&limit=20": {
      items: ALL_SOURCES.filter((r) => r.error_code === "schema_mismatch"),
      next_cursor: "cur_next",
      total: 35,
    },
  });
  await show();
  const asked = calledPaths(fetch);
  // No unfiltered list: every board and lane request names what it wants.
  expect(asked).not.toContain("/api/pipeline/sources");
  expect(asked).not.toContain("/api/pipeline/verdicts");
  expect(asked).toContain("/api/pipeline/verdicts?state=held&limit=20");
  expect(asked).toContain("/api/pipeline/verdicts?state=stopped&limit=20");
  const board = screen.getByRole("region", { name: "단계별 현황" });
  const summarize = within(board).getByRole("region", { name: "요약" });
  const stopped = within(summarize).getByRole("list", {
    name: "요약 단계의 멈춘 원본",
  });
  expect(within(stopped).getByText("schema_mismatch")).toBeVisible();
  expect(
    within(summarize).getByText("멈춘 원본 35건 중 최근 1건만 표시"),
  ).toBeVisible();
});

it("opens a source's trace and loads its bodies only on request", async () => {
  const fetch = stub();
  await show();
  const lanes = screen.getByRole("region", { name: "Verdict 위치" });
  await act(async () => {
    fireEvent.click(
      within(lanes).getAllByRole("link", { name: /분기 예산 검토 회의/ })[0],
    );
  });
  await settle();
  expect(
    screen.getByRole("heading", { level: 2, name: "분기 예산 검토 회의" }),
  ).toBeVisible();
  const timeline = screen.getByRole("region", { name: "단계 타임라인" });
  const summarize = within(timeline).getByRole("rowheader", {
    name: "요약",
  }).parentElement!;
  expect(within(summarize).getByText("1분 10초")).toBeVisible();
  const calls = screen.getByRole("table", { name: "이 원본의 LLM 호출" });
  expect(within(calls).getAllByRole("row")).toHaveLength(
    sourceTrace.llm_calls.length + 1,
  );
  expect(within(calls).getByText("옛 버전")).toBeVisible();
  const review = screen.getByRole("region", { name: "검토와 Verdict" });
  expect(within(review).getByText("revision 2")).toBeVisible();
  expect(within(review).getByText("피드백 있음")).toBeVisible();
  expect(screen.getByRole("link", { name: /일정 #43/ })).toHaveAttribute(
    "href",
    `/pipeline?thread=${THREAD}`,
  );

  // No body anywhere until asked for.
  expect(calledPaths(fetch).some((p) => p.endsWith("/content"))).toBe(false);
  expect(calledPaths(fetch)).not.toContain("/api/session");
  expect(screen.queryByText(/이번 분기 예산안/)).not.toBeInTheDocument();
  await act(async () => {
    fireEvent.click(screen.getByRole("button", { name: "원문 보기" }));
  });
  await settle();
  expect(screen.getByText(/이번 분기 예산안/)).toBeVisible();
  expect(screen.getByText("후속 회의 시각을 함께 적어 주세요.")).toBeVisible();
  await act(async () => {
    fireEvent.click(screen.getByRole("button", { name: "원문 닫기" }));
  });
  expect(screen.queryByText(/이번 분기 예산안/)).not.toBeInTheDocument();
});

it("draws a Thread's lineage with its nodes and connections", async () => {
  const { container } = await show({ kind: "thread", id: THREAD });
  expect(screen.getByText("예산 검토 후속 회의")).toBeVisible();
  const diagram = screen.getByRole("region", {
    name: "어떻게 이 Thread가 되었나",
  });
  for (const label of [
    /^원본/,
    /^Script/,
    /^검토 문서revision 1/,
    /^Verdict편집/,
  ])
    expect(within(diagram).getByRole("link", { name: label })).toBeVisible();
  // A review node opens the source it reviews.
  expect(
    within(diagram).getByRole("link", { name: /^Verdict편집/ }),
  ).toHaveAttribute("href", `/pipeline?source=${SOURCE}`);
  expect(
    within(diagram).getByRole("link", { name: /^LLM 호출loom\.summary\.call/ }),
  ).toHaveAttribute("href", "/pipeline?prompt=loom.summary.call");
  expect(
    within(diagram).getByRole("link", { name: /^Thread결정 #42/ }),
  ).toHaveAttribute("href", expect.stringContaining("thread=thr_"));
  // The Thread itself is marked, not linked; Wiki and Action are shown.
  expect(diagram.querySelector('[aria-current="true"]')).toHaveTextContent(
    "일정 #43",
  );
  expect(within(diagram).getByText("calendar.register")).toBeVisible();
  const paths = container.querySelectorAll("path[data-edge]");
  expect(paths).toHaveLength(threadLineage.lineage.edges.length);
  expect(container.querySelectorAll("path[data-inferred]")).toHaveLength(0);

  await act(async () => {
    fireEvent.click(
      within(diagram).getByRole("link", { name: /^LLM 호출loom\.approve#/ }),
    );
  });
  await settle();
  expect(
    screen.getByRole("heading", { level: 2, name: "loom.approve" }),
  ).toBeVisible();
  expect(screen.getByText(promptDetail.path)).toBeVisible();
  // Only the named slot is marked; other braces are the template's own text.
  expect(screen.getByText("{{dictionary_tag_rules}}").tagName).toBe("MARK");
  const template = screen.getByText(/출력 예:/);
  expect(template.tagName).toBe("PRE");
  expect(template.querySelectorAll("mark")).toHaveLength(1);
});

it("draws two kinds of link between the same two nodes", async () => {
  const [first] = threadLineageHumanEdit.lineage.edges;
  const id = threadLineageHumanEdit.thread.thread_id;
  stub({
    [`/api/pipeline/threads/${id}`]: {
      ...threadLineageHumanEdit,
      lineage: {
        ...threadLineageHumanEdit.lineage,
        edges: [first, { ...first, kind: "recorded" }],
      },
    },
  });
  const { container } = await show({ kind: "thread", id });
  expect(
    [...container.querySelectorAll("path[data-edge]")].map((p) =>
      p.getAttribute("data-edge"),
    ),
  ).toEqual(["retracts", "recorded"]);
  expect(screen.getByText(/연결 목록 \(2\)/)).toBeInTheDocument();
});

it("marks the inferred links of imported history and keeps it readable", async () => {
  const { container } = await show({ kind: "thread", id: IMPORTED_THREAD });
  const inferred = container.querySelectorAll("path[data-inferred]");
  expect([...inferred].map((p) => p.getAttribute("data-edge"))).toEqual([
    "summarized",
    "recorded",
  ]);
  for (const path of inferred)
    expect(path.getAttribute("stroke-dasharray")).toBeTruthy();
  expect(screen.getAllByText("LLM 호출 기록 없음")).toHaveLength(2);
  expect(
    container.querySelectorAll('path[data-edge="decided"]')[0],
  ).not.toHaveAttribute("stroke-dasharray");
});

it("shows an imported source without jobs or LLM calls", async () => {
  await show({ kind: "source", id: IMPORTED });
  expect(
    screen.getByRole("heading", { level: 2, name: "지난달 운영 회의" }),
  ).toBeVisible();
  expect(
    screen.getByText("이전된 기록이라 LLM 호출 기록이 없습니다."),
  ).toBeVisible();
  expect(
    screen.getByText("이전된 기록이라 작업 기록이 없습니다."),
  ).toBeVisible();
  const timeline = screen.getByRole("region", { name: "단계 타임라인" });
  expect(within(timeline).getAllByText("완료").length).toBeGreaterThan(0);
});

it("reloads the summary and open detail once per burst of events", async () => {
  const fetch = stub();
  await show({ kind: "source", id: SOURCE });
  const count = (path: string) =>
    calledPaths(fetch).filter((p) => p === path).length;
  expect(count("/api/pipeline/summary")).toBe(1);
  const stream = FakeEventSource.instances[0];
  act(() => {
    stream.open();
    stream.emit("stage.changed");
    stream.emit("review.applied");
    stream.emit("stage.changed");
  });
  await act(() => vi.advanceTimersByTimeAsync(300));
  expect(count("/api/pipeline/summary")).toBe(2);
  expect(count(`/api/pipeline/sources/${SOURCE}`)).toBe(2);
  expect(screen.getByText("실시간 갱신 중")).toBeVisible();
});

it("keeps updating while events come faster than the server answers", async () => {
  let served = 0;
  stub({
    // Each answer takes longer than the reload interval and carries a later time.
    "/api/pipeline/summary": () =>
      new Promise((resolve) =>
        setTimeout(() => {
          served += 1;
          resolve({
            ...summary,
            generated_at: `2026-12-01T15:${String(served).padStart(2, "0")}:00+09:00`,
          });
        }, 3000),
      ),
  });
  render(<Harness start={{ kind: "overview" }} />);
  const stream = FakeEventSource.instances[0];
  act(() => stream.open());
  for (let t = 0; t < 10000; t += 200) {
    act(() => stream.emit("stage.changed"));
    await act(() => vi.advanceTimersByTimeAsync(200));
  }
  // Answers kept arriving and reached the screen despite the steady stream.
  expect(served).toBeGreaterThanOrEqual(3);
  expect(screen.getByText(/기준/)).not.toHaveTextContent("15:01");
});

it("polls instead when the event stream is refused", async () => {
  const fetch = stub();
  await show();
  const count = () =>
    calledPaths(fetch).filter((p) => p === "/api/pipeline/summary").length;
  act(() => FakeEventSource.instances[0].fail());
  expect(screen.getByText(/실시간 연결이 끊겨/)).toBeVisible();
  const before = count();
  // The retry never opens; the screen keeps itself fresh on the poll interval.
  await act(() => vi.advanceTimersByTimeAsync(POLL_MS + 300));
  expect(FakeEventSource.instances.length).toBeGreaterThan(1);
  expect(count()).toBeGreaterThan(before);
  expect(screen.getByText(/실시간 연결이 끊겨/)).toBeVisible();
});

it("tells the server lacks the API rather than showing an empty pipeline", async () => {
  stubFetch({});
  await show();
  expect(screen.getByRole("alert")).toHaveTextContent(
    "서버가 이 기능을 아직 제공하지 않을 수 있습니다",
  );
  expect(screen.getByRole("link", { name: /파이프라인/ })).toHaveAttribute(
    "aria-current",
    "page",
  );
});

it("says so when nothing has been collected yet", async () => {
  const empty = {
    ...summary,
    stages: summary.stages.map((s) => ({
      ...s,
      counts: { waiting: 0, running: 0, done: 0, failed: 0, held: 0 },
      oldest_waiting_at: null,
    })),
    flows: {
      reviews_open: 0,
      verdicts: { received: 0, applying: 0, held: 0, stopped: 0, applied: 0 },
    },
    recent_threads: [],
  };
  const fetch = stub({ "/api/pipeline/summary": empty });
  await show();
  expect(screen.getByText(/아직 수집된 원본이 없습니다/)).toBeVisible();
  expect(screen.getByText("아직 기록된 Thread가 없습니다.")).toBeVisible();
  // Nothing to show, so no list is asked for.
  expect(
    calledPaths(fetch).filter((p) => /\/(sources|verdicts)\?/.test(p)),
  ).toEqual([]);
});

beforeEach(() => {
  stub();
});
