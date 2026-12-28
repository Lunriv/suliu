import { useState, type ReactNode } from "react";
import type { Options } from "./controls";
import { Facts } from "./forms";
import { ReportTable } from "./records";
import { Ref } from "./ui";

type Checks = { total: number; passed: number; failed: number; unknown: number; unchecked: number };
type Measure = {
  valid: number; eligible: number; missing: number; null: number; unknown: number;
  status?: string; denominator?: string | null;
};
type Group = { members: number; measures: Record<string, Measure> };
type Partition = { candidates: number; selected: number; totalOrder: boolean; ties: number };
export type Evidence = {
  nature?: string;
  assessmentRef?: string;
  methodVersion?: string;
  newObservation?: boolean;
  parents?: number;
  candidates?: number;
  input?: Checks;
  output?: Checks;
  selected?: number;
  beforeLimit?: number;
  work?: number;
  events?: Record<string, number>;
  matching?: { matchedPairs: number; unmatched: number; padded: number; maxFanout?: number };
  population?: number;
  groups?: Group[];
  partitions?: Partition[];
};

const labels: Options = {
  parents: "父项", candidates: "候选", selected: "入选", beforeLimit: "截取前",
  population: "总体", work: "计算工作量", matchedPairs: "匹配对", unmatched: "未匹配",
  padded: "补空", maxFanout: "最大扇出", converted: "已转换", invalid: "无效",
  substituted: "已替代", masked: "已脱敏", filled: "已填补", missing: "缺席", null: "显式空",
  absent: "数组缺席", nullArray: "显式空数组值", emptyArray: "空数组", elements: "展开项", nullElements: "空元素",
};
const states: Options = {
  ok: "已计量", empty: "无有效项", uncovered: "未完全覆盖",
  unknown_denominator: "分母未知", zero_denominator: "分母为零",
};

function DetailTable({ title, columns, children }: {
  title: string; columns: string[]; children: () => ReactNode[][];
}) {
  const [open, setOpen] = useState(false);
  return <details onToggle={(e) => setOpen(e.currentTarget.open)}>
    <summary>{title}</summary>
    {open && <ReportTable columns={columns} rows={children()} />}
  </details>;
}

function GroupMetrics({ groups }: { groups: Group[] }) {
  const denominator = groups.some((g) => Object.values(g.measures).some((m) => Object.hasOwn(m, "denominator")));
  const columns = ["组", "组内成员", "度量", "纳入", "有效", "缺席", "显式空", "未知", "状态"];
  if (denominator) columns.push("分母");
  return <DetailTable title={"度量依据 · " + groups.length + " 组"} columns={columns}>
    {() => groups.flatMap((group, i) => Object.entries(group.measures).map(([key, m]) => [
      i + 1, group.members, key, m.eligible, m.valid, m.missing, m.null, m.unknown,
      m.status ? states[m.status] ?? m.status : "—",
      m.denominator === null ? "未知" : m.denominator ?? "—",
    ]))}
  </DetailTable>;
}

export function Metrics({ data }: { data: Evidence }) {
  if (data.nature === "assessment") return <div className="notice">
    <p>沿用原判断{data.methodVersion && " · 方法版本 " + data.methodVersion}
      {data.newObservation === false && " · 本次计算不增加观察"}</p>
    {data.assessmentRef && <Ref name="判断引用" value={data.assessmentRef} />}
  </div>;
  const checks = [["筛选前", data.input], ["输出", data.output]] as const;
  return <>
    <Facts values={{ ...data, ...data.matching }} labels={labels} />
    {checks.some(([, check]) => !!check) && <DetailTable
      title="输入与输出核查" columns={["位置", "合计", "通过", "未通过", "未知", "未检查"]}>
      {() => checks.flatMap(([name, c]) => c ? [[name, c.total, c.passed, c.failed, c.unknown, c.unchecked]] : [])}
    </DetailTable>}
    {data.events && Object.keys(data.events).length > 0 && <details>
      <summary>处理事件</summary><Facts values={data.events} labels={labels} />
    </details>}
    {!!data.groups?.length && <GroupMetrics groups={data.groups} />}
    {!!data.partitions?.length && <DetailTable
      title={"同分与排序 · " + data.partitions.length + " 个分区"} columns={["分区", "候选", "入选", "同分组数", "次序确定"]}>
      {() => (data.partitions ?? []).map((p, i) => [i + 1, p.candidates, p.selected, p.ties, p.totalOrder ? "是" : "否"])}
    </DetailTable>}
  </>;
}
