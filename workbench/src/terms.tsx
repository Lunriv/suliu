import type { Path } from "./api";
import { type Change, type Options, Choice, Integer, PathInput, Text, Toggle } from "./controls";

export const levels: Options = { L0: "平台发出", L1: "对方签收", L2: "实际使用", L3: "效果回传" };
export type Terms = {
  source: string;
  binding?: number;
  issuer: string;
  path: Path;
  level: string;
  basis: string;
  windowStart?: string;
  windowEnd?: string;
};
export const newTerms = (): Terms => ({ source: "", issuer: "", level: "L0", basis: "", path: [""] });
export function completeTerms(value?: Terms) {
  return !value || !!(value.source && value.issuer && value.basis && value.path.every((key) => key.length)
    && value.binding && value.binding > 0 && Number.isSafeInteger(value.binding)
    && !!value.windowStart === !!value.windowEnd);
}

export function TermsFields({ value, onChange }: { value: Terms; onChange: Change<Terms> }) {
  const edit = (patch: Partial<Terms>) => onChange({ ...value, ...patch });
  return <div className="fields">
    <Text required title="材料来源引用" value={value.source} onChange={(source) => edit({ source })} />
    <Integer required title="绑定修订号" min={1} value={value.binding} onChange={(binding) => edit({ binding })} />
    <Text required title="签发方" value={value.issuer} onChange={(issuer) => edit({ issuer })} />
    <PathInput title="材料对象路径" value={value.path} onChange={(path) => edit({ path })} />
    <Choice title="回传约定" options={levels} value={value.level}
      onChange={(level) => edit({ level, windowStart: undefined, windowEnd: undefined })} />
    <Text required title="约定依据" value={value.basis} onChange={(basis) => edit({ basis })} />
    {value.level === "L3" && <>
      <Text title="观察期开始" placeholder="可选，带时区" required={!!value.windowEnd}
        value={value.windowStart} onChange={(start) => edit({ windowStart: start || undefined })} />
      <Text title="观察期结束" placeholder="可选，带时区" required={!!value.windowStart}
        value={value.windowEnd} onChange={(end) => edit({ windowEnd: end || undefined })} />
    </>}
  </div>;
}

export function OptionalTerms({ value, onChange, title = "交付前约定回传" }: {
  value?: Terms; onChange: Change<Terms | undefined>; title?: string;
}) {
  return <div className="studio entry-main">
    <Toggle title={title} value={!!value} onChange={(v) => onChange(v ? newTerms() : undefined)} />
    {value && <TermsFields value={value} onChange={onChange} />}
  </div>;
}
