export type Path = string[];
export type Field = {
  label?: string;
  meaning?: string;
  nullable?: boolean;
  required?: boolean;
  value: Value;
};
export type Value = {
  type: string;
  items?: Value;
  fields?: Record<string, Field>;
  precision?: number;
  scale?: number;
  dimension?: string;
  unit?: string;
  minimum?: string;
  maximum?: string;
  additive?: boolean;
  vocabulary?: string;
  values?: string[];
  itemNullable?: boolean;
};
export const templates: Record<string, Omit<Value, 'type'>> = {
  text: {},
  boolean: {},
  date: {},
  instant: { precision: 3 },
  integer: { minimum: "0", maximum: "9223372036854775807" },
  decimal: { precision: 18, scale: 2 },
  enum: { vocabulary: "", values: [] },
  object: { fields: {} },
  array: { items: { type: "text" }, itemNullable: false },
};
export type Descriptor = {
  fields: Record<string, Field>;
  ordered: boolean;
  grain: string;
  key: Path[];
  coverage: string;
};
export type Condition = { path: Path; op: string; value?: string | boolean | null };
export type Mask = { path: Path; method: "redact" | "round"; scale?: number | null };
export type CalculationInput = {
  project: Path[]; expression: Path[]; masks: Mask[]; filters: Condition[]; count: boolean;
};
export type SupplyTarget = {kind:"asset"|"dataset"|"product";ref:string};
export type PublicPort = {
  input: {target:SupplyTarget;port:string;selection:string;role:string;ordinal:number};
  project: Path[];
  descriptor: Descriptor;
};
export type Operation = {
  ports?: PublicPort[];
  operation: string;
  bindings: { operationId: string }[];
  conditions?: string[];
  inputs?: unknown[];
  constraints?: {
    paths?: Path[];
    explicitPaths?: Path[];
    maxAdditionPrecision?: number;
    fileFormat?: string;
    resume?: string;
    volumeUnit?: string;
    resumeView?: string;
  };
  fields?: { project: Path[]; filters: Condition[]; add: Path[]; distinct: Path[] };
  outputs?: { encoding?: Record<string, string>; mode: string; shape: string; mediaType: string };
};
export type Spec = {
  calculationInput?: CalculationInput;
  supplies?: (SupplyTarget & {description:{operationId:string;target:string;kind:string;supply:boolean}})[];
  operations: Operation[];
  descriptor?: Descriptor;
  revision?: string;
  constraints: { maxMembers: number; maxResponseBytes: number; expires?: string };
};
const conditions = new Set([
  "current_authorization", "current_selection", "result_available", "destination_required",
  "response_size", "execution_budget", "same_dimension_and_unit", "coverage",
  "input_compatibility", "combination_authorization", "output_disclosure", "active_calculation_revision",
  "method_parameters", "new_evidence", "exploration_budget", "compatible_reference", "vector_compatibility",
]);
export function understands(operation: Operation) {
  if (operation.conditions?.some((condition) => !conditions.has(condition))) return false;
  const output = operation.outputs;
  return !output || (output.mediaType === "application/json" && output.mode === "inline" &&
    ["records", "independent_ports", "scalar", "record", "collection", "ranked_hits", "analysis", "exploration", "profile"].includes(output.shape));
}
export type Auth = { domain: string; purpose: string; token: string };
export type TimeBasis = {
  content: string; selection: string; adoptedAt: string; validAt?: string; knownAt?: string;
};
export type Result = {
  contents?: { content: string; selection?: string; scopeKey?: string; timeBasis?: TimeBasis }[];
  result: Record<string, unknown>[];
  descriptor: Descriptor;
  encoding: Record<string, string>;
  deliveryRef: string;
  coverage: string;
  truncated: boolean;
  limitations: string[];
  multiplicity: string;
};
export type Action = string | readonly [operation: string, operationId: string];
export type ResumeBasis = { deliveryRef: string; confirmed: number[] };
type FileRequest = { volumeMembers?: number; resume?: ResumeBasis & { number: number } };
export type DownloadedVolume = {
  deliveryRef: string;
  volume: {
    number: number;
    volumeCount: number;
    start: number;
    length: number;
    members: number;
    documentSha256: string;
  };
  bytes: Blob;
  digest: string;
  verified: boolean;
};
type Address = string | Record<string, string | number>;
type Parameter = { name: string; in: string };
type DocumentType = {
  $ref?: string;
  anyOf?: DocumentType[];
  oneOf?: DocumentType[];
  properties?: { kind?: { const?: string }; feedback?: DocumentType; query?: DocumentType };
};
type Protocol = {
  operationId: string;
  parameters?: Parameter[];
  requestBody?: { content?: { "application/json"?: { schema: DocumentType } } };
};
type Schema = {
  paths: Record<string, { get?: Protocol; post?: Protocol; parameters?: Parameter[] }>;
  components?: { schemas?: Record<string, DocumentType> };
};
type Route = {
  method: string;
  url: string;
  params: Parameter[];
  bodyFields: Set<string>;
  kinds: Set<string>;
  feedback: Set<string>;
};

function branches(schema: Schema, body?: DocumentType) {
  const parts = body?.anyOf ?? body?.oneOf ?? (body ? [body] : []);
  return parts.map((part) => part.$ref ? schema.components?.schemas?.[part.$ref.split("/").at(-1)!] : part);
}

function requestOptions(schema: Schema, body?: DocumentType) {
  const variants = new Map<string, boolean>();
  const bodyFields = new Set<string>();
  for (const part of branches(schema, body)) {
    for (const key of Object.keys(part?.properties ?? {})) bodyFields.add(key);
    // 文件首卷的约定写在 query 内。普通读取与正式供应共用无 kind 的入口。
    const nested = part?.properties?.kind ? undefined : part?.properties?.query;
    for (const variant of nested ? branches(schema, nested) : [part]) {
      const props = variant?.properties;
      const kind = props?.kind?.const ?? "";
      if (!kind && !(props && ("inputs" in props || "evaluation" in props))) continue;
      variants.set(kind, (variants.get(kind) ?? true) && !!props?.feedback);
    }
  }
  const kinds = new Set([...variants.keys()].filter(Boolean));
  const feedback = new Set([...variants.keys()].filter((key) => variants.get(key)));
  return { kinds, feedback, bodyFields };
}

// 单一位置可以沿用单引用。多个位置必须明确给出各参数名，不能根据出现次序猜测。
function address(route: Route, ref?: Address) {
  const params = route.params.filter((p) => p.in === "path");
  if (typeof ref === "string" && params.length !== 1)
    throw new Error("请分别指定路径中的目标和修订");
  const values = typeof ref === "string" ? { [params[0].name]: ref } : (ref ?? {});
  if (Object.keys(values).some((k) => !params.some((p) => p.name === k)))
    throw new Error("路径参数与公开协议不匹配");
  return route.url.replace(/\{([^}]+)\}/g, (_, key) => {
    const value = values[key];
    if (!Object.hasOwn(values, key) || value == null || ["", ".", ".."].includes(String(value)))
      throw new Error("请补充路径参数 " + key);
    return encodeURIComponent(String(value));
  });
}

const reasons: Record<string, string> = {
  unauthenticated: "凭据无效，请重新连接",
  forbidden: "当前身份或用途无权执行此操作",
  copy_in_use: "该范围存在占用、保管责任或处置限制，请重新清查",
  isolation_required: "删除前须先隔离对应位置",
  evidence_time: "材料时间须在撤回和交付之后，且不能晚于当前时间",
  unconfirmed_delivery: "交接尚未确认，请先核对实际发放范围",
  delivery_unconfirmed: "尚无完整的交付确认，请核对本次实际发放记录",
  lineage_not_proven: "当前依据不足以导出确切的字段关系，请查看原交付和血缘记录",
  destination_not_bound: "本次交付尚未登记去向。获准的接收方可从交付血缘预览中登记。",
  destination_already_bound: "本次交付已登记去向，无法覆盖。点击「查看指定去向」核对原记录。",
  invalid_destination_mapping: "请为每个实际输出字段指定一个不同的目的字段，并核对观察范围。",
  not_found: "目标不存在或不可见",
  invalid_request: "请检查必填项、引用和参数格式",
  invalid_definition: "定义不符合模型约束",
  invalid_query: "查询参数不符合要求",
  unsupported_type: "当前不支持该类型",
  adoption_stopped: "此修订已停止新增采用，请选择已获准的修订",
  revision_retired: "此修订已退役，仅保留获准的历史解释",
  invalid_retirement_scope: "请核对修订类型及停止范围",
  backdated_retirement: "生效时间须在未来，立即生效请留空",
  retirement_conflict: "此范围已有决定，请重新查看修订",
  stop_required: "须先在全部适用范围停止新增采用并生效",
  revision_conflict: "前版不匹配，请核对修订",
  binding_conflict: "绑定已变化，请核实前版",
  progress_changed: "分区进度已变化，请重新查询接收进度",
  segment_conflict: "分段方式、位置或游标与接收记录不符，请核对分区进度",
  response_limit: "响应超限，请缩小范围",
  input_limit: "输入范围超限，降低返回条数无法减少扫描量",
  observation_key_required: "独立核验需要一个可用的观察单位键，请核对模型与字段权限",
  output_limit: "无法完整返回，请调整条数限制",
  retrieval_limit: "检索单元超限，请缩小输入范围或调整切分",
  shorter_fragments_required: "请缩短查询、切分长文本或改用连续片段匹配",
  text_required: "请核对文本路径与检索内容",
  media_location_required: "请补充原件版本和位置",
  invalid_media_location: "请核对媒体类型、原件版本和坐标范围",
  invalid_interval: "请核对区间边界和记录位置",
  vector_unavailable: "当前服务未启用向量检索，可继续使用文本检索",
  invalid_vector: "请核对向量维数与各项数值",
  zero_query_vector: "余弦相似度查询不能使用全零向量",
  unnormalized_vector: "该向量空间要求单位长度，请核对归一化规则",
  incompatible_space: "向量空间与本次输入不匹配，请核对编码版本和字段路径",
  member_limit: "批次成员数超限",
  incomplete_batch: "当前批次不满足读取条件",
  exact_string_required: "精确小数请用字符串提交",
  duplicate_field: "存在重复字段键",
  database_busy: "数据库连接繁忙，请稍后再试",
  query_canceled: "数据库执行时间超限",
  identity_conflict: "定义或关系已有其他决定，请核对标识与前版",
  change_not_permitted: "变化动作或身份依据与当前来源契约不符",
  invalid_change: "本提交没有可评估的变化声明",
  revision_dispute: "同一源修订存在冲突材料，需先核实",
  correction_unresolved: "修订依据不完整或没有可采用的变化，请查看批次对账",
  correction_required: "该变化需要修订采用，不能直接覆盖现有版本",
  submission_conflict: "同一送达编号的内容不一致",
  invalid_field_scope: "字段或成员范围无效",
  cursor_expired: "目录已变化，请刷新范围",
  observation_conflict: "请核对两次观察的来源身份和观察时间",
  field_mapping_conflict: "请核对原字段和目标路径，避免将同一观察字段重复对应",
  target_stopped: "目标已退出或候选已撤销，请核对原决定",
  selection_conflict: "指定时点没有对应选择，或采用、供应选择已变化，请重新读取能力",
  requirement_conflict: "模型或采用要求已变化，请核对当前依据",
  content_conflict: "内容版不属于当前数据集或分区",
  scope_conflict: "分区未登记或与另一分区重叠",
  selection_not_admitted: "选区含不可采用的成员",
  order_unproven: "有序集合需要明确的段间顺序",
  duplicate_key: "组合后出现重复键",
  incompatible_input: "来源与目标解释不兼容",
  no_applicable_members: "当前范围没有符合入选条件的成员",
  empty_not_allowed: "质量规则不允许空集",
  approval_required: "质量判断已通过，仍需有权批准才能采用",
  judgment_inapplicable: "该决定不适用于本次内容版、要求、阶段或用途，请重新核查",
  quality_failed: "候选内容未达到当前质量要求",
  control_count_mismatch: "实际成员数量与约定不符",
  rule_inapplicable: "当前用途或时间不满足规则",
  insufficient_evidence: "质量证据不足",
  outside_agreed_window: "回传材料的观察期超出了交付前约定的范围",
  trial_not_comparable: "两组实发记录的比较条件不一致",
  observation_incomplete: "观察记录须来自采用后的实发，并达到约定的观察时长",
  finding_changed: "发现已变化，请重新查阅并核对主张",
  independent_copy_required: "现有表示无法满足保存要求",
  missing_authority: "缺少授权依据",
  calculation_stopped: "该修订已停止新调用",
  duplicate_input: "同一输入角色的序号不能重复",
  duplicate_output: "输出名称须唯一",
  unknown_input: "请检查步骤使用的角色和序号",
  unknown_node: "找不到引用的计算步骤",
  unknown_port: "找不到该步骤的输出",
  unknown_local_field: "字段不在上一步的输出中",
  unknown_parameter: "请先声明参数",
  unproven_components: "无法确认合计与有效数来自同一完整分组，请核对取值字段、筛选条件及成员范围",
  scalar_required: "该位置需要单个值",
  members_required: "该位置需要记录或集合",
  cycle: "步骤之间存在循环引用",
  work_limit: "已超出本次计算允许的工作量",
  intermediate_limit: "中间结果超限",
  plan_limit: "计算步骤过多",
  inexact_result: "无法精确表示，请核对小数位数和舍入要求",
  unsupported_operator: "此运算暂不可用",
  budget_missing: "当前范围尚未设置预算",
  budget_exhausted: "可用额度不足",
  run_ended: "本次运行已结束，请查看最近运行",
  deadline_elapsed: "已超过执行期限",
  authority_changed: "执行权限已变化",
  usage_conflict: "计量状态或结算依据不符，请重新核对原工作",
  invalid_usage: "请核对计量单位和实际用量",
  load_high: "当前负载较高，暂缓执行",
  version_conflict: "版本已变化，请核对前版",
  exchange_changed: "原卷依据已变化，不能用新数据续领",
  unknown_volume: "卷号不在原交付范围内",
  invalid_parameter: "参数值与声明的类型不符",
  missing_parameter: "本次计算缺少必要参数",
  null_parameter: "该参数不允许为空",
  unknown_field: "请检查字段路径",
  missing_input: "所选端缺少必要输入",
  incompatible_operands: "参与运算的两项类型不匹配",
  incompatible_measure: "量纲或单位不一致",
  conversion_rule_required: "需要明确的转换规则",
  unsupported_precision: "指定精度超出当前支持范围",
  incomplete_input: "本次输入未完全覆盖",
  fixed_replay_required: "请使用原运行的固定计算要求",
  run_conflict: "运行已变更或尚未完成，请核对最近运行",
  result_expired: "结果已到期，不能再使用",
  result_closed: "结果已停止使用",
  operator_unavailable: "此运算暂不可用",
  exclusive_disclosure: "当前接收范围不能同时获得这些结果",
};
export const reasonText = (reason: string) =>
  Object.hasOwn(reasons, reason) ? reasons[reason] : "操作未完成";
export class ApiError extends Error {
  constructor(
    public status: number,
    public reason: string,
    ref?: string,
    location?: string | string[],
    missing?: string[],
  ) {
    super(
      [
        reasonText(reason),
        reason,
        Array.isArray(location) ? location.join(" / ") : location,
        Array.isArray(missing) && missing.length ? "缺少 " + missing.join("、") : "",
        ref && "排查号 " + ref,
      ]
        .filter(Boolean)
        .join(" · "),
    );
  }
}
export function client(auth: Auth) {
  const base = new URL("../", window.location.href);
  const routes = new Map<string, Route>();
  let root: Spec;
  function binding(action: Action, spec = root, kind?: string) {
    if (action === "capabilities") return "getCapabilities";
    const [operation, requested] = typeof action === "string" ? [action] : action;
    const ids = new Set(spec.operations
      .filter((o) => o.operation === operation && understands(o))
      .flatMap((o) => o.bindings.map((b) => b.operationId))
      .filter((id) => routes.has(id) && (!requested || id === requested) && (!kind || routes.get(id)!.kinds.has(kind))));
    return ids.size === 1 ? [...ids][0] : undefined;
  }
  function permits(action: Action, spec = root, kind?: string) {
    const id = binding(action, spec, kind);
    return !!id && routes.has(id);
  }
  function acceptsQuery(action: Action, name: string) {
    const id = binding(action);
    return !!id && !!routes.get(id)?.params.some((p) => p.in === "query" && p.name === name);
  }
  function acceptsBody(action: Action, name: string) {
    const id = binding(action);
    return !!id && !!routes.get(id)?.bodyFields.has(name);
  }
  function branch(operation: string, kind: string, spec = root): Action | undefined {
    const id = binding(operation, spec, kind);
    return id ? [operation, id] : undefined;
  }
  function canSetTerms(action: Action, spec = root, kind?: string) {
    const id = binding(action, spec, kind);
    return !!id && !!routes.get(id)?.feedback.has(kind ?? "")
      && permits(["review_feedback", "bindFeedback"])
      && permits(["verify_delivery", "verifyDelivery"], spec);
  }
  async function request(
    action: Action,
    args: object = {},
    ref?: Address,
    spec?: Spec,
    members?: string,
    file?: FileRequest,
  ) {
    const id = binding(action, spec);
    const route = id && routes.get(id);
    if (!route) throw new Error("此操作未开通或无法确定唯一的公开入口");
    if (id === "query" && "kind" in args && !route.kinds.has(String(args.kind)))
      throw new Error("当前协议不支持此查询方式");
    const path = address(route, ref);
    const data = { domain: auth.domain, purpose: auth.purpose, scope: ["batch"], ...args };
    const get = route.method === "GET";
    const search = new URLSearchParams();
    if (get) for (const [k, v] of Object.entries(data)) {
      if (v == null) continue;
      if (!route.params.some((p) => p.in === "query" && p.name === k))
        throw new Error("当前协议不支持参数 " + k);
      for (const part of Array.isArray(v) ? v : [v]) search.append(k, String(part));
    }
    const body = file ? { query: data, mediaType: "application/json", ...file } : data;
    let payload = JSON.stringify(body, (_, v) => {
      if (typeof v === "number" && !Number.isSafeInteger(v))
        throw new Error("序号或计数超出可精确表示的整数范围。精确数值请按文本填写。");
      return v;
    });
    // 保留原始数值词法和重复键，整段须先验证为一个 JSON 数组。
    if (members !== undefined) {
      if (!Array.isArray(JSON.parse(members))) throw new Error("成员必须是 JSON 数组");
      payload = payload.slice(0, -1) + ',"members":' + members + "}";
    }
    const res = await fetch(new URL(path.slice(1) + (get ? "?" + search : ""), base), {
      method: route.method,
      headers: { Authorization: "Bearer " + auth.token, "Content-Type": "application/json" },
      body: get ? undefined : payload,
      cache: "no-store",
    }).catch(() => {
      throw new Error(get ? "连接中断，请重新查证" : "连接中断，处理结果未知。请先核对原决定，避免重复提交。");
    });
    if (res.ok) return res;
    const value = await json(res);
    throw new ApiError(res.status, value.reason, value.requestRef, value.location, value.missing);
  }
  async function json(res: Response) {
    return res.json().catch(() => {
      const delivery = res.headers.get("X-Delivery-Ref");
      const requestRef = res.headers.get("X-Request-Ref");
      const evidence = [
        delivery && "交付引用 " + delivery,
        requestRef && "排查号 " + requestRef,
      ].filter(Boolean);
      throw new Error(["响应未完整读取，请先查证原决定或交付", ...evidence].join(" · "));
    });
  }
  async function call<T>(action: Action, args?: object, ref?: Address, spec?: Spec, members?: string): Promise<T> {
    return json(await request(action, args, ref, spec, members));
  }
  async function volume(query: object, spec: Spec, file: FileRequest): Promise<DownloadedVolume> {
    const response = await request(["query", "downloadFile"], query, undefined, spec, undefined, file);
    const deliveryRef = response.headers.get("X-Delivery-Ref");
    const digest = response.headers.get("X-Volume-SHA256");
    if (!deliveryRef || !digest) throw new Error("缺少原交付引用或卷摘要，请先查证交付");
    const failed = "本卷未通过校验，请查证交付 " + deliveryRef;
    let buffer: ArrayBuffer;
    let parsed: Pick<DownloadedVolume, "deliveryRef" | "volume">;
    try {
      buffer = await response.arrayBuffer();
      parsed = JSON.parse(new TextDecoder("utf-8", { fatal: true }).decode(buffer));
    } catch {
      throw new Error(failed);
    }
    if (deliveryRef !== parsed.deliveryRef || parsed.volume?.number !== (file.resume?.number ?? 0) ||
      (file.resume && file.resume.deliveryRef !== deliveryRef)) throw new Error(failed);
    const verified = !!crypto.subtle;
    if (verified) {
      const hash = await crypto.subtle.digest("SHA-256", buffer);
      const hex = Array.from(new Uint8Array(hash), (b) => b.toString(16).padStart(2, "0")).join("");
      if (hex !== digest) throw new Error(failed);
    }
    return { deliveryRef, volume: parsed.volume, digest, verified, bytes: new Blob([buffer], { type: "application/json" }) };
  }
  async function open() {
    const schema: Schema = await (await fetch(new URL("openapi.json", base), { cache: "no-store" })).json();
    for (const [url, methods] of Object.entries(schema.paths)) {
      if (!url.startsWith("/api/v1/")) continue;
      for (const method of ["get", "post"] as const) {
        const info = methods[method];
        if (!info?.operationId) continue;
        routes.set(info.operationId, {
          url,
          method: method.toUpperCase(),
          params: [...(methods.parameters ?? []), ...(info.parameters ?? [])],
          ...requestOptions(schema, info.requestBody?.content?.["application/json"]?.schema),
        });
      }
    }
    root = await call<Spec>("capabilities");
    return {
      call,
      volume,
      branch,
      acceptsQuery,
      acceptsBody,
      canSetTerms,
      root,
      domain: auth.domain,
      permits,
      has: (name: string) =>
        root.operations.some(
          (o) => o.operation === name && understands(o) && o.bindings.some((b) => routes.has(b.operationId)),
        ),
    };
  }
  return open();
}
export type Client = Awaited<ReturnType<typeof client>>;
export const pathName = (p: Path) =>
  p.map((s) => (s.includes(" / ") ? JSON.stringify(s) : s)).join(" / ");
export function maskName(mask: Mask) {
  const method = mask.method === "redact" ? "遮盖"
    : mask.method === "round" && mask.scale != null ? "保留 " + mask.scale + " 位小数" : "暂不支持的规则";
  return pathName(mask.path) + " · " + method;
}
export const typeName = (v: Value): string =>
  (
    ({
      text: "文本",
      boolean: "布尔",
      integer: "整数",
      enum: "枚举",
      date: "日期",
      instant: "时刻",
      object: "对象",
      decimal: "定点数",
      array: "数组",
    }) as Record<string, string>
  )[v.type] ?? v.type;
export const coverage: Record<string, string> = {
  complete: "完整覆盖",
  partial: "部分覆盖",
  unknown: "覆盖待核",
};
export const precision = (v: Value) =>
  v.precision != null ? " (" + v.precision + (v.scale != null ? ", " + v.scale : "") + ")" : "";
