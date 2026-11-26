"use client";

import { useState } from "react";
import { CalendarClock, Trash2 } from "lucide-react";
import { api } from "@/lib/api";
import type { MaintenanceWindow, Monitor } from "@/lib/types";
import { Button, CardBody, ErrorNote, Field, Input } from "@/components/ui";
import { absoluteTime } from "@/lib/utils";

/**
 * Schedule and cancel planned maintenance.
 *
 * The inputs work in the visitor's local time; values are converted to an
 * explicit-UTC ISO string before they leave the browser, so the backend never
 * has to guess a zone. While a window is active the scheduler keeps checking
 * but the engine suppresses the results — this panel says so.
 */

/** ISO with timezone offset, suitable for the API, from a datetime-local value. */
function toIso(localValue: string): string {
  // datetime-local gives "YYYY-MM-DDTHH:mm" with no zone; Date interprets it
  // as local time and getTimezoneOffset stamps the correct offset.
  return new Date(localValue).toISOString();
}

/** datetime-local value ("YYYY-MM-DDTHH:mm") in local time from an ISO string. */
function toLocalInput(iso: string): string {
  const date = new Date(iso);
  const pad = (n: number) => String(n).padStart(2, "0");
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())}T${pad(
    date.getHours(),
  )}:${pad(date.getMinutes())}`;
}

function defaultStart(): string {
  return toLocalInput(new Date().toISOString());
}

function defaultEnd(): string {
  return toLocalInput(new Date(Date.now() + 60 * 60 * 1000).toISOString());
}

export function MaintenancePanel({
  monitor,
  windows,
  reload,
}: {
  monitor: Monitor;
  windows: MaintenanceWindow[];
  reload: () => void;
}) {
  const [reason, setReason] = useState("");
  const [starts, setStarts] = useState(defaultStart());
  const [ends, setEnds] = useState(defaultEnd());
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const submit = async (event: React.FormEvent) => {
    event.preventDefault();
    setSaving(true);
    setError(null);
    try {
      if (new Date(ends).getTime() <= new Date(starts).getTime()) {
        throw new Error("The end must be after the start.");
      }
      await api.createMaintenance(monitor.id, {
        reason,
        starts_at: toIso(starts),
        ends_at: toIso(ends),
      });
      setReason("");
      reload();
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setSaving(false);
    }
  };

  const cancel = async (windowId: number) => {
    if (!confirm("Cancel this maintenance window? Checks recorded inside it are kept.")) return;
    setError(null);
    try {
      await api.deleteMaintenance(monitor.id, windowId);
      reload();
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    }
  };

  return (
    <CardBody className="space-y-4">
      {monitor.under_maintenance ? (
        <div
          role="status"
          className="flex items-start gap-2.5 rounded-lg border px-3 py-2.5 text-xs"
          style={{
            borderColor: "color-mix(in srgb, var(--color-maintenance) 35%, transparent)",
            backgroundColor: "color-mix(in srgb, var(--color-maintenance) 10%, transparent)",
          }}
        >
          <CalendarClock
            className="mt-0.5 h-4 w-4 shrink-0"
            style={{ color: "var(--color-maintenance)" }}
            aria-hidden
          />
          <div>
            <p className="font-medium" style={{ color: "var(--color-maintenance)" }}>
              Maintenance in progress
            </p>
            <p className="mt-0.5 text-[var(--color-ink-muted)]">
              {monitor.active_maintenance?.reason} · checks keep running and are stored, but
              failures open no incidents and send no alerts until the window ends.
            </p>
          </div>
        </div>
      ) : null}

      {error ? <ErrorNote message={error} /> : null}

      <form onSubmit={submit} className="space-y-3">
        <Field label="Reason" htmlFor="mw-reason">
          <Input
            id="mw-reason"
            value={reason}
            onChange={(event) => setReason(event.target.value)}
            placeholder="Database upgrade, dependency rollout…"
            maxLength={255}
            required
          />
        </Field>
        <div className="grid gap-3 sm:grid-cols-2">
          <Field label="Starts (local time)" htmlFor="mw-starts">
            <Input
              id="mw-starts"
              type="datetime-local"
              value={starts}
              onChange={(event) => setStarts(event.target.value)}
              required
            />
          </Field>
          <Field label="Ends (local time)" htmlFor="mw-ends">
            <Input
              id="mw-ends"
              type="datetime-local"
              value={ends}
              onChange={(event) => setEnds(event.target.value)}
              required
            />
          </Field>
        </div>
        <div className="flex justify-end">
          <Button type="submit" variant="primary" size="sm" loading={saving} disabled={!reason}>
            <CalendarClock className="h-3.5 w-3.5" aria-hidden />
            Schedule maintenance
          </Button>
        </div>
      </form>

      <div className="border-t border-[var(--color-border)] pt-3">
        <p className="mb-2 text-[11px] uppercase tracking-wide text-[var(--color-ink-subtle)]">
          Scheduled windows
        </p>
        {windows.length === 0 ? (
          <p className="text-xs text-[var(--color-ink-muted)]">
            No maintenance scheduled. Checks outside a window follow the normal incident rules.
          </p>
        ) : (
          <ul className="space-y-2">
            {windows.map((window) => (
              <li
                key={window.id}
                className="flex flex-wrap items-center justify-between gap-2 rounded-lg border px-3 py-2"
                style={{
                  borderColor: window.active
                    ? "color-mix(in srgb, var(--color-maintenance) 35%, transparent)"
                    : undefined,
                }}
              >
                <div className="min-w-0">
                  <p className="truncate text-xs font-medium">{window.reason}</p>
                  <p className="mt-0.5 font-mono text-[11px] text-[var(--color-ink-subtle)]">
                    {absoluteTime(window.starts_at)} → {absoluteTime(window.ends_at)}
                  </p>
                </div>
                <div className="flex items-center gap-2">
                  {window.active ? (
                    <span
                      className="rounded-md px-2 py-0.5 text-[11px] font-medium"
                      style={{
                        color: "var(--color-maintenance)",
                        backgroundColor:
                          "color-mix(in srgb, var(--color-maintenance) 14%, transparent)",
                      }}
                    >
                      active
                    </span>
                  ) : null}
                  <button
                    type="button"
                    aria-label={`Cancel maintenance: ${window.reason}`}
                    onClick={() => cancel(window.id)}
                    className="rounded-md p-1.5 text-[var(--color-ink-subtle)] transition-colors hover:bg-[var(--color-surface-raised)] hover:text-[var(--color-down)]"
                  >
                    <Trash2 className="h-3.5 w-3.5" aria-hidden />
                  </button>
                </div>
              </li>
            ))}
          </ul>
        )}
      </div>
    </CardBody>
  );
}
