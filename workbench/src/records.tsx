import type { ReactNode } from "react";
import { typeName, precision, type Descriptor, type Path, type Value } from "./api";

export function fieldAt(model: Descriptor, path: Path) {
  let f = model.fields[path[0]];
  for (const k of path.slice(1)) {
    let value = f.value;
    while (value.items) value = value.items;
    f = value.fields![k];
  }
  return f;
}
export function Cell({ v, x, encoding }: { v: Value; x: unknown; encoding: Record<string, string> }) {
  if (x === undefined) return <em>缺键</em>;
  if (x === null) return <em>显式空</em>;
  if (x === "") return <em>空字符串</em>;
  const code = encoding[v.type];
  if (code === "ordered-array" && Array.isArray(x) && v.items)
    return x.length ? (
      <ol start={0}>
        {x.map((part, i) => (
          <li key={i}>
            <Cell v={v.items!} x={part} encoding={encoding} />
          </li>
        ))}
      </ol>
    ) : (
      <>[]</>
    );
  if (code === "keyed-object" && v.fields && typeof x === "object") {
    const fields = Object.entries(v.fields);
    return fields.length ? (
      <dl>
        {fields.map(([k, f]) => (
          <div key={k}>
            <dt>{k}</dt>
            <dd>
              <Cell
                v={f.value}
                x={Object.hasOwn(x, k) ? (x as Record<string, unknown>)[k] : undefined}
                encoding={encoding}
              />
            </dd>
          </div>
        ))}
      </dl>
    ) : (
      <>{"{}"}</>
    );
  }
  if (
    ![
      "base10-string",
      "fixed-point-string",
      "iso8601-with-offset",
      "iso8601-date",
      "json-boolean",
      "string",
    ].includes(code)
  )
    return <em>不支持此编码</em>;
  return <span className="literal">{String(x)}</span>;
}

export function ReportTable({ columns, rows }: { columns: string[]; rows: ReactNode[][] }) {
  return <div className="scroll records">
    <table className="report">
      <thead><tr>{columns.map((name) => <th key={name}>{name}</th>)}</tr></thead>
      <tbody>{rows.map((row, i) => <tr key={i}>
        {columns.map((label, n) => <td key={label} data-label={label}><span className="literal">{row[n]}</span></td>)}
      </tr>)}</tbody>
    </table>
  </div>;
}

export function Rows({ descriptor, rows, encoding }: {
  descriptor: Descriptor;
  rows: Record<string, unknown>[];
  encoding: Record<string, string>;
}) {
  const fields = Object.entries(descriptor.fields).map(([key, { value }]) => ({
    key, value, type: [typeName(value) + precision(value), value.unit].filter(Boolean).join(" "),
  }));
  return (
    <div className="scroll records">
      <table>
        <thead>
          <tr>
            <th>#</th>
            {fields.map(({ key, type }) => <th key={key}>{key}<small>{type}</small></th>)}
          </tr>
        </thead>
        <tbody>
          {rows.map((row, i) => (
            <tr key={i}>
              <td data-label="行号">{i + 1}</td>
              {fields.map(({ key, value, type }) => (
                <td key={key} data-output={key} data-label={key + " · " + type}>
                  <Cell
                    v={value}
                    encoding={encoding}
                    x={Object.hasOwn(row, key) ? row[key] : undefined}
                  />
                </td>
              ))}
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}
