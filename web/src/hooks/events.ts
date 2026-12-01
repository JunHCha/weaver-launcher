import { useEffect, useRef, useState } from "react";
import { PIPELINE_TOPICS } from "../lib/pipeline";

/**
 * live: the stream is open; connecting: opening it; polling: it failed (or the
 * server refused with 503) and screens reload on a timer until a retry opens
 * it again; paused: the tab is hidden, so the subscription slot is returned.
 */
export type StreamMode = "connecting" | "live" | "polling" | "paused";

/** `full` asks for everything again: a gap (truncated, reconnect, tab shown). */
type Listener = {
  notify: (full: boolean) => void;
  mode: (mode: StreamMode) => void;
};

export const EVENTS_URL = "/api/events";
export const EVENT_BATCH_MS = 300;
/** Reloads after events are at least this far apart, however busy the stream. */
export const REFRESH_MIN_MS = 2000;
export const POLL_MS = 15000;
export const RETRY_MIN_MS = 2000;
export const RETRY_MAX_MS = 60000;
/** A stream must stay open this long before the retry delay starts over. */
export const STABLE_MS = 10000;

/** One EventSource per tab, shared by every subscriber and closed with the last. */
class EventHub {
  private readonly listeners = new Set<Listener>();
  private source: EventSource | null = null;
  private retry: ReturnType<typeof setTimeout> | undefined;
  private poll: ReturnType<typeof setInterval> | undefined;
  private stable: ReturnType<typeof setTimeout> | undefined;
  private delay = RETRY_MIN_MS;
  private gap = false;
  private current: StreamMode = "connecting";

  add(listener: Listener) {
    this.listeners.add(listener);
    if (this.listeners.size === 1) {
      document.addEventListener("visibilitychange", this.visibility);
      if (document.hidden) this.setMode("paused");
      else this.open();
    } else listener.mode(this.current);
  }

  remove(listener: Listener) {
    this.listeners.delete(listener);
    if (this.listeners.size) return;
    document.removeEventListener("visibilitychange", this.visibility);
    this.close();
    if (hub === this) hub = null;
  }

  private emit(full: boolean) {
    for (const l of this.listeners) l.notify(full);
  }

  private setMode(mode: StreamMode) {
    this.current = mode;
    for (const l of this.listeners) l.mode(mode);
  }

  private close() {
    clearTimeout(this.retry);
    clearInterval(this.poll);
    clearTimeout(this.stable);
    this.retry = this.poll = this.stable = undefined;
    this.source?.close();
    this.source = null;
  }

  private open() {
    clearTimeout(this.retry);
    this.retry = undefined;
    if (typeof EventSource === "undefined") return this.fail();
    const source = new EventSource(EVENTS_URL);
    this.source = source;
    for (const topic of PIPELINE_TOPICS)
      source.addEventListener(topic, () => this.emit(false));
    source.addEventListener("truncated", () => this.emit(true));
    source.onopen = () => {
      if (this.source !== source) return;
      clearInterval(this.poll);
      this.poll = undefined;
      // A stream the server drops right after opening keeps backing off.
      clearTimeout(this.stable);
      this.stable = setTimeout(() => {
        this.stable = undefined;
        this.delay = RETRY_MIN_MS;
      }, STABLE_MS);
      this.setMode("live");
      if (this.gap) this.emit(true);
      this.gap = false;
    };
    source.onerror = () => {
      if (this.source === source) this.fail();
    };
    if (this.current !== "polling") this.setMode("connecting");
  }

  /** Back off before reopening and poll meanwhile (a 503 closes the stream). */
  private fail() {
    this.source?.close();
    this.source = null;
    clearTimeout(this.stable);
    this.stable = undefined;
    this.gap = true;
    if (this.poll === undefined)
      this.poll = setInterval(() => this.emit(false), POLL_MS);
    this.setMode("polling");
    clearTimeout(this.retry);
    this.retry = setTimeout(() => this.open(), this.delay);
    this.delay = Math.min(this.delay * 2, RETRY_MAX_MS);
  }

  private readonly visibility = () => {
    if (document.hidden) {
      this.close();
      this.gap = true;
      this.setMode("paused");
    } else {
      this.delay = RETRY_MIN_MS;
      this.gap = false;
      this.open();
      this.emit(true);
    }
  };
}

let hub: EventHub | null = null;

/**
 * Calls `refresh` once per burst of events (300 ms after the first), never
 * sooner than REFRESH_MIN_MS after the previous refresh, with `full` when any
 * of them meant a gap; skips a refresh that falls due while the tab is hidden
 * (showing it reloads everything). Returns how the screen is kept fresh.
 */
export function usePipelineEvents(
  refresh: (full: boolean) => void,
  enabled = true,
): StreamMode {
  const latest = useRef(refresh);
  useEffect(() => {
    latest.current = refresh;
  });
  const [mode, setMode] = useState<StreamMode>("connecting");
  useEffect(() => {
    if (!enabled) return;
    let timer: ReturnType<typeof setTimeout> | undefined;
    let full = false;
    let last = -Infinity;
    const listener: Listener = {
      notify(gap) {
        full ||= gap;
        if (timer !== undefined) return;
        const wait = Math.max(
          EVENT_BATCH_MS,
          last + REFRESH_MIN_MS - Date.now(),
        );
        timer = setTimeout(() => {
          timer = undefined;
          if (document.hidden) return;
          const wasFull = full;
          full = false;
          last = Date.now();
          latest.current(wasFull);
        }, wait);
      },
      mode: setMode,
    };
    hub ??= new EventHub();
    const owner = hub;
    owner.add(listener);
    return () => {
      clearTimeout(timer);
      owner.remove(listener);
    };
  }, [enabled]);
  return mode;
}
