import type { Evaluated, Included } from "./calculation";

// 字段顺序不影响记录。数组顺序、缺席、空值和精确数值的原始字符串都参与比较。
function canonical(value: unknown): string {
  return JSON.stringify(value, (_, item) => {
    if (!item || typeof item !== "object" || Array.isArray(item)) return item;
    return Object.fromEntries(Object.keys(item).sort().map((key) => [key, item[key]]));
  });
}

function complete(value: Evaluated, port: string): Included["rows"] {
  const [output] = value.outputs;
  if (value.deliveryRef && !value.failures.length && value.outputs.length === 1 &&
    output.key === port && output.mode === "inline" && output.truncated === false &&
    output.coverage === "complete" && output.descriptor.coverage === "complete" &&
    output.rows && output.members === output.rows.length) return output.rows;
}

export function compareDeliveries(first: Evaluated, second: Evaluated, port: string) {
  const left = complete(first, port);
  const right = complete(second, port);
  if (!left || !right || first.deliveryRef === second.deliveryRef)
    return "需要两次独立、完整且未截断的交付，当前无法确认结果是否一致。";

  const structure = ({ encoding, outputs: [item] }: Evaluated) =>
    canonical([encoding, item.shape, item.descriptor]);
  if (structure(first) !== structure(second)) return "结构或编码不同，无法按同一口径比较。";

  if (first.outputs[0].descriptor.ordered) {
    const n = Math.min(left.length, right.length);
    for (let i = 0; i < n; i++) {
      if (canonical(left[i]) !== canonical(right[i])) return "按顺序比较，第 " + (i + 1) + " 项起有差异。";
    }
    return left.length === right.length ? "结构、内容和顺序一致。" : "前 " + n + " 项一致，成员总数不同。";
  }

  const counts = new Map<string, number>();
  for (const row of left) {
    const key = canonical(row);
    counts.set(key, (counts.get(key) ?? 0) + 1);
  }
  let matches = 0;
  for (const row of right) {
    const key = canonical(row);
    const n = counts.get(key);
    if (n) { counts.set(key, n - 1); matches++; }
  }
  return matches === left.length && matches === right.length
    ? "结构、内容和重复次数一致。"
    : "按重复次数比较，重算少 " + (left.length - matches) + " 项，多 " + (right.length - matches) + " 项。";
}
