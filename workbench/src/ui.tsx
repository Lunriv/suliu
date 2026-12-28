import { useEffect, useLayoutEffect, useRef, useState, type ReactNode } from "react";
import { AlertCircle, Check, Copy, Download, LoaderCircle } from "lucide-react";
import { ApiError } from "./api";

export function useTask<T>(denied?: (e: ApiError) => void) {
  const [data, setData] = useState<T>();
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const serial = useRef(0);
  useLayoutEffect(() => () => { serial.current++; }, []);
  function clear() {
    serial.current++;
    setData(undefined);
    setBusy(false);
    setError("");
  }
  async function run(fn: () => Promise<T>, accepted?: (value: T) => void) {
    clear();
    const n = serial.current;
    setBusy(true);
    try {
      const value = await fn();
      if (n === serial.current) {
        setData(value);
        accepted?.(value);
      }
    } catch (e) {
      if (n !== serial.current) return;
      if (e instanceof ApiError && ([401, 403, 404].includes(e.status) || e.reason === "selection_conflict")) denied?.(e);
      setError(
        e instanceof SyntaxError ? "请检查 JSON 格式" : e instanceof Error ? e.message : "请求失败",
      );
    } finally {
      if (n === serial.current) setBusy(false);
    }
  }
  const status = busy ? (
    <p className="inline muted" role="status">
      <LoaderCircle className="spin" />
      正在处理…
    </p>
  ) : error ? (
    <div className="warning" role="alert">
      <AlertCircle />
      {error}
    </div>
  ) : null;
  return { data, busy, run, clear, status };
}

export function Field({ title, children }: { title: string; children: ReactNode }) {
  return (
    <label className="field">
      <span>{title}</span>
      {children}
    </label>
  );
}
export function Ref({ name, value }: { name: string; value: string }) {
  const code = useRef<HTMLElement>(null);
  const [status, setStatus] = useState("");
  useLayoutEffect(() => setStatus(""), [value]);
  useLayoutEffect(() => {
    if (status !== "copied") return;
    const timer = setTimeout(() => setStatus(""), 1200);
    return () => clearTimeout(timer);
  }, [status]);
  return (
    <div className="ref">
      <span>{name}</span>
      <code ref={code}>{value}</code>
      <button
        className="icon"
        title={"复制" + name}
        type="button"
        onBlur={() => setStatus("")}
        onClick={async () => {
          try {
            await navigator.clipboard.writeText(value);
            if (code.current?.textContent === value) setStatus("copied");
          } catch {
            if (!code.current || code.current.textContent !== value) return;
            window.getSelection()?.selectAllChildren(code.current);
            setStatus("manual");
          }
        }}
      >
        {status === "copied" ? <Check /> : <Copy />}
      </button>
      {status === "manual" && <small role="status">浏览器未允许自动复制，请手动复制引用。</small>}
    </div>
  );
}
export function Raw({ data, title = "查看公开描述" }: { data: unknown; title?: string }) {
  return (
    <details>
      <summary>{title}</summary>
      <pre>{JSON.stringify(data, null, 2)}</pre>
    </details>
  );
}
export function SaveFile({ bytes, name, label }: { bytes: Blob; name: string; label: string }) {
  const [url, setUrl] = useState("");
  useEffect(() => {
    const link = URL.createObjectURL(bytes);
    setUrl(link);
    return () => URL.revokeObjectURL(link);
  }, [bytes]);
  return url ? <a href={url} download={name} className="inline"><Download />{label}</a> : null;
}
export function Tabs({
  choices,
  active,
  select,
}: {
  choices: string[];
  active: string;
  select: (value: string) => void;
}) {
  return (
    <div className="tabs">
      {choices.map((t) => (
          <button key={t} aria-pressed={active === t} onClick={() => select(t)} className={active === t ? "selected" : ""}>
          {t}
        </button>
      ))}
    </div>
  );
}
export function Count({ children }: { children: ReactNode }) {
  return <span className="badge">{children}</span>;
}
export function Empty({ children }: { children: ReactNode }) {
  return <div className="empty">{children}</div>;
}

export type Page<T> = { items: T[]; nextCursor: string | null };

export function Pager({ page, load, name }: {
  page: Page<unknown>; load: (cursor?: string) => void; name: string;
}) {
  const { nextCursor } = page;
  return <div className="row">
    <button className="text" type="button" onClick={() => load()}>{name}首页</button>
    {nextCursor && <button className="text" type="button" onClick={() => load(nextCursor)}>下一页{name}</button>}
  </div>;
}
