// Doubles for the dashboard's two network boundaries: fetch (answered from the
// server-generated examples) and EventSource (driven by the test).
import { vi } from "vitest";

export class FakeEventSource {
  static instances: FakeEventSource[] = [];
  readonly url: string;
  closed = false;
  onopen: (() => void) | null = null;
  onerror: (() => void) | null = null;
  private readonly listeners = new Map<string, (() => void)[]>();

  constructor(url: string) {
    this.url = url;
    FakeEventSource.instances.push(this);
  }

  addEventListener(type: string, listener: () => void) {
    this.listeners.set(type, [...(this.listeners.get(type) ?? []), listener]);
  }

  close() {
    this.closed = true;
  }

  /** The server accepted the stream. */
  open() {
    this.onopen?.();
  }

  /** The server sent `event: <type>`. */
  emit(type: string) {
    for (const listener of this.listeners.get(type) ?? []) listener();
  }

  /** The connection dropped or the server answered 503. */
  fail() {
    this.onerror?.();
  }

  static get open(): FakeEventSource[] {
    return FakeEventSource.instances.filter((s) => !s.closed);
  }

  static install() {
    FakeEventSource.instances = [];
    vi.stubGlobal("EventSource", FakeEventSource);
  }
}

export type Route = unknown | ((init?: RequestInit) => unknown);

/**
 * Answers `/api/...` paths (query included) from `routes`, then from
 * `fallback` (undefined: not found); a missing path is a 404, a route that is
 * a number answers that status, a route may answer later (a promise).
 * Returns the fetch spy.
 */
export function stubFetch(
  routes: Record<string, Route>,
  fallback: (url: string) => unknown = () => undefined,
) {
  const spy = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input);
    const route = url in routes ? routes[url] : fallback(url);
    if (route === undefined)
      return new Response(JSON.stringify({ detail: "Not Found" }), {
        status: 404,
      });
    const body = await (typeof route === "function" ? route(init) : route);
    if (typeof body === "number") return new Response("{}", { status: body });
    return new Response(JSON.stringify(body), {
      status: 200,
      headers: { "Content-Type": "application/json" },
    });
  });
  vi.stubGlobal("fetch", spy);
  return spy;
}

export const calledPaths = (spy: ReturnType<typeof stubFetch>) =>
  spy.mock.calls.map(([input]) => String(input));
