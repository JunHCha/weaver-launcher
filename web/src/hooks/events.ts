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
export const POLL_MS = 15000;
export const RETRY_MIN_MS = 2000;
export const RETRY_MAX_MS = 60000;

/** One EventSource per tab, shared by every subscriber and closed with the last. */
class EventHub {
  private readonly listeners = new Set<Listener>();
  private source: EventSource | null = null;
  private retry: ReturnType<typeof setTimeout> | undefined;
  private poll: ReturnType<typeof setInterval> | undefined;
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
    this.retry = this.poll = undefined;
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
      this.delay = RETRY_MIN_MS;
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
 * Calls `refresh` once per burst of events (300 ms), with `full` when any of
 * them meant a gap; returns how the screen is being kept fresh.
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
    const listener: Listener = {
      notify(gap) {
        full ||= gap;
        if (timer !== undefined) return;
        timer = setTimeout(() => {
          const wasFull = full;
          timer = undefined;
          full = false;
          latest.current(wasFull);
        }, EVENT_BATCH_MS);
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
