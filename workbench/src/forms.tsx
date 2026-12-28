import { useLayoutEffect, type ReactNode } from "react";
import { type Action, type Client } from "./api";
import { type Options } from "./controls";
import { Field, useTask } from "./ui";

export function Box({ name, title, optional = false, min, value, placeholder }: {
  name: string; title: string; optional?: boolean; min?: number; value?: string | number; placeholder?: string;
}) {
  return <Field title={title}>
    <input name={name} aria-label={title} required={!optional} defaultValue={value}
      type={min == null ? "text" : "number"} min={min} max={min == null ? undefined : Number.MAX_SAFE_INTEGER}
      placeholder={placeholder} />
  </Field>;
}

export function PickOne({ name, title, options, value }: {
  name: string; title: string; options: Options; value?: string;
}) {
  return <Field title={title}>
    <select aria-label={title} name={name} defaultValue={value}>
      {Object.entries(options).map(([key, label]) => <option key={key} value={key}>{label}</option>)}
    </select>
  </Field>;
}

export function Values(form: HTMLFormElement) {
  const data = new FormData(form);
  const text = (k: string) => String(data.get(k) ?? "");
  return {
    text, maybe: (k: string) => text(k) || undefined,
    int: (k: string) => text(k) ? Number(text(k)) : undefined,
    lines: (k: string) => text(k).split(/\r?\n/).map((s) => s.trim()).filter(Boolean),
    checked: (k: string) => data.has(k),
  };
}
export type Inputs = ReturnType<typeof Values>;
export type Request = { action: Action; args?: object; path?: Record<string, string | number> };

// 核对仅针对当时的指令、范围和依据。若更改其中任何一项，需要重新确认。
export function clearConfirmation({ currentTarget: form, target }: { currentTarget: HTMLFormElement; target: EventTarget }) {
  if (target instanceof HTMLInputElement && target.type === "checkbox" && target.required) return;
  for (const input of form.querySelectorAll<HTMLInputElement>('input[type=checkbox][required],input[name=approval]')) {
    if (input !== target) input.checked = false;
  }
}

export function Operation<T>({ api, request, button, children, result, watch, once, danger, disabled }: {
  api: Client;
  request: (inputs: Inputs) => Request;
  button: string;
  children: ReactNode;
  result: (data: T) => ReactNode;
  watch?: unknown;
  once?: boolean;
  danger?: boolean;
  disabled?: boolean;
}) {
  const task = useTask<T>();
  useLayoutEffect(() => { task.clear(); }, [watch]);
  return <div className="stack">
    <form className="panel" onChange={(e) => { clearConfirmation(e); task.clear(); }} onSubmit={(e) => {
      e.preventDefault();
      if (disabled || task.busy || (once && task.data != null)) return;
      const form = Values(e.currentTarget);
      task.run(async () => {
        const { action, args, path } = request(form);
        return api.call<T>(action, args, path);
      });
    }}>
      <fieldset className="stack" disabled={task.busy}>
        {children}
        <div className="row start">
          <button className={danger ? "danger" : "primary"} disabled={disabled || (once && !!task.data)}>{button}</button>
        </div>
      </fieldset>
      {task.status}
    </form>
    {task.data != null && result(task.data)}
  </div>;
}

export function Facts({ values, labels = {} }: { values: Record<string, unknown>; labels?: Options }) {
  const items = Object.entries(values).filter(([, v]) => typeof v === "string" || typeof v === "number");
  if (!items.length) return null;
  return <dl className="facts">
    {items.map(([key, value]) => <div key={key}>
      <dt>{Object.hasOwn(labels, key) ? labels[key] : key}</dt><dd>{String(value)}</dd>
    </div>)}
  </dl>;
}
