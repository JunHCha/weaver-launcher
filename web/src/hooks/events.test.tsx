// A tab keeps one event stream however many screens listen, reloads once per
// burst of events, gives the stream back while hidden and reloads everything
// when shown again, and falls back to polling (with a backed-off retry) when
// the stream fails or the server refuses it.
import { act, render } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { FakeEventSource } from "../test/pipelineDoubles";
import {
  EVENTS_URL,
  POLL_MS,
  RETRY_MIN_MS,
  usePipelineEvents,
  type StreamMode,
} from "./events";

let hidden = false;
beforeEach(() => {
  vi.useFakeTimers();
  FakeEventSource.install();
  hidden = false;
  vi.spyOn(document, "hidden", "get").mockImplementation(() => hidden);
});
afterEach(() => {
  vi.useRealTimers();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

function Listener({
  refresh,
  onMode,
}: {
  refresh: (full: boolean) => void;
  onMode?: (mode: StreamMode) => void;
}) {
  const mode = usePipelineEvents(refresh);
  onMode?.(mode);
  return <p>{mode}</p>;
}

const setHidden = (value: boolean) =>
  act(() => {
    hidden = value;
    document.dispatchEvent(new Event("visibilitychange"));
  });

it("shares one stream between screens and closes it with the last one", () => {
  const one = render(<Listener refresh={vi.fn()} />);
  const two = render(<Listener refresh={vi.fn()} />);
  expect(FakeEventSource.instances).toHaveLength(1);
  expect(FakeEventSource.instances[0].url).toBe(EVENTS_URL);
  one.unmount();
  expect(FakeEventSource.open).toHaveLength(1);
  two.unmount();
  expect(FakeEventSource.open).toHaveLength(0);
  expect(vi.getTimerCount()).toBe(0);
});

it("reloads once for a burst of topic events", async () => {
  const refresh = vi.fn();
  render(<Listener refresh={refresh} />);
  const stream = FakeEventSource.instances[0];
  act(() => stream.open());
  act(() => {
    stream.emit("stage.changed");
    stream.emit("review.decided");
    stream.emit("llm.gate");
  });
  expect(refresh).not.toHaveBeenCalled();
  await act(() => vi.advanceTimersByTimeAsync(300));
  expect(refresh.mock.calls).toEqual([[false]]);
  act(() => stream.emit("unknown.topic"));
  await act(() => vi.advanceTimersByTimeAsync(300));
  expect(refresh).toHaveBeenCalledTimes(1);
});

it("reloads everything after a truncated notice", async () => {
  const refresh = vi.fn();
  render(<Listener refresh={refresh} />);
  const stream = FakeEventSource.instances[0];
  act(() => {
    stream.open();
    stream.emit("stage.changed");
    stream.emit("truncated");
  });
  await act(() => vi.advanceTimersByTimeAsync(300));
  expect(refresh.mock.calls).toEqual([[true]]);
});

it("closes the stream while the tab is hidden and reloads everything when shown", async () => {
  const refresh = vi.fn();
  const view = render(<Listener refresh={refresh} />);
  act(() => FakeEventSource.instances[0].open());
  setHidden(true);
  expect(FakeEventSource.open).toHaveLength(0);
  expect(view.getByText("paused")).toBeInTheDocument();
  await act(() => vi.advanceTimersByTimeAsync(POLL_MS * 2));
  expect(refresh).not.toHaveBeenCalled();
  setHidden(false);
  expect(FakeEventSource.open).toHaveLength(1);
  await act(() => vi.advanceTimersByTimeAsync(300));
  expect(refresh.mock.calls).toEqual([[true]]);
});

it("does not open a stream for a tab that starts hidden", () => {
  hidden = true;
  const view = render(<Listener refresh={vi.fn()} />);
  expect(FakeEventSource.instances).toHaveLength(0);
  expect(view.getByText("paused")).toBeInTheDocument();
});

it("polls while the stream is refused and retries it with a growing delay", async () => {
  const refresh = vi.fn();
  const view = render(<Listener refresh={refresh} />);
  act(() => FakeEventSource.instances[0].fail());
  expect(FakeEventSource.open).toHaveLength(0);
  expect(view.getByText("polling")).toBeInTheDocument();

  // First retry after the minimum delay; it is refused again.
  await act(() => vi.advanceTimersByTimeAsync(RETRY_MIN_MS));
  expect(FakeEventSource.instances).toHaveLength(2);
  act(() => FakeEventSource.instances[1].fail());
  // The next retry waits twice as long.
  await act(() => vi.advanceTimersByTimeAsync(RETRY_MIN_MS * 2 - 1));
  expect(FakeEventSource.instances).toHaveLength(2);
  await act(() => vi.advanceTimersByTimeAsync(1));
  expect(FakeEventSource.instances).toHaveLength(3);
  act(() => FakeEventSource.instances[2].fail());

  // Meanwhile screens reload on the poll interval.
  refresh.mockClear();
  await act(() => vi.advanceTimersByTimeAsync(POLL_MS));
  expect(refresh).toHaveBeenCalledWith(false);

  // Once a retry opens, polling stops and the gap is filled with a full reload.
  expect(FakeEventSource.instances).toHaveLength(4);
  const live = FakeEventSource.instances[3];
  expect(live.closed).toBe(false);
  refresh.mockClear();
  act(() => live.open());
  expect(view.getByText("live")).toBeInTheDocument();
  await act(() => vi.advanceTimersByTimeAsync(300));
  expect(refresh.mock.calls).toEqual([[true]]);
  refresh.mockClear();
  await act(() => vi.advanceTimersByTimeAsync(POLL_MS * 2));
  expect(refresh).not.toHaveBeenCalled();
});
