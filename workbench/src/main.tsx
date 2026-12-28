import { useState, useRef } from "react";
import { createRoot } from "react-dom/client";
import {
  ArrowRight,
  ArrowUpRight,
  Boxes,
  ChevronRight,
  Database,
  GitFork,
  Layers3,
  LogOut,
  RefreshCw,
  ShieldCheck,
  Workflow,
  Activity,
  ChartColumnIncreasing,
} from "lucide-react";
import { client, type Auth, type Client } from "./api";
import { Field, useTask } from "./ui";
import { Explore } from "./explore";
import { Intake } from "./intake";
import { Govern } from "./govern";
import { type CalculationEntry, Calculate, canCalculate } from "./calculate";
import { Operations, canOperate } from "./operations";
import { Analysis, canAnalyze } from "./analysis";
import type { ProfileEntry } from "./profile";
import "./style.css";
import "./studio.css";

const pages = [
  { name: "模型与接入", icon: Boxes, sub: "核对来源结构，定义模型，绑定来源并确认接收情况。" },
  { name: "数据探索", icon: Database, sub: "按含义查找数据，核对字段与可用范围，或用已知引用直接读取。" },
  { name: "追溯与治理", icon: GitFork, sub: "核对实际依赖、交付去向和撤回范围。" },
  { name: "清洗与转换", icon: Workflow, sub: "配置步骤，按需取用各个输出并核对实际范围。", allowed: canCalculate },
  { name: "运行与反馈", icon: Activity, sub: "核对任务、用量、回传材料和连续供应的实际进度。", allowed: canOperate },
  { name: "检索与分析", icon: ChartColumnIncreasing, sub: "定位获准内容，核对观察范围、统计依据和复验结论。", allowed: canAnalyze },
];
function Connection({ connect }: { connect: (a: Auth, c: Client) => void }) {
  const task = useTask<Client>();
  return (
    <section className="welcome">
      <form
        onChange={task.clear}
        onSubmit={(e) => {
          e.preventDefault();
          const f = new FormData(e.currentTarget);
          const auth = {
            token: String(f.get("token")).trim(),
            domain: String(f.get("domain")),
            purpose: String(f.get("purpose")),
          };
          task.run(() => client(auth), (value) => connect(auth, value));
        }}
      >
        <span className="emblem">
          <Layers3 />
        </span>
        <h2>连接数据域</h2>
        <p>填写凭据与用途，查看当前可用的数据和操作。</p>
        <Field title="访问凭据">
          <input
            name="token"
            type="password"
            autoComplete="off"
            required
            placeholder="输入访问令牌"
          />
        </Field>
        <div className="grid">
          <Field title="数据域">
            <input required name="domain" placeholder="域标识" />
          </Field>
          <Field title="用途">
            <input required name="purpose" placeholder="已授权用途" />
          </Field>
        </div>
        {task.status}
        <button className="primary" disabled={task.busy}>
          进入工作台 <ArrowRight />
        </button>
        <small>
          <ShieldCheck /> 凭据仅在当前页面使用
        </small>
      </form>
      <div className="diagram" aria-hidden="true">
        <svg viewBox="0 0 400 410" fill="none">
          <defs>
            <linearGradient id="face" x2=".8" y2="1">
              <stop stopColor="#f4fdff" />
              <stop offset="1" stopColor="#b1d2ff" />
            </linearGradient>
            <linearGradient id="base">
              <stop stopColor="#709cfe" />
              <stop offset="1" stopColor="#305ce8" />
            </linearGradient>
            <pattern id="grid" width="52" height="30" patternUnits="userSpaceOnUse">
              <path d="M0 0L52 30M0 30L52 0" stroke="#bed1ee" strokeWidth=".75" />
            </pattern>
          </defs>
          <path fill="url(#grid)" d="M0 0H400V410H0Z" />
          <g stroke="#5482f0" strokeDasharray="4 5">
            <path d="M35 300L105 260V94L159 63M350 286L290 250V142L352 107M50 172L150 230V320L199 348" />
          </g>
          {[240, 190, 140].map((y, i) => (
            <g key={y} transform={"translate(200 " + y + ")"} strokeLinejoin="round">
              <path
                d="M-118 0L0 68L118 0V14L0 82L-118 14Z"
                fill={i === 2 ? "#82b9fa" : "url(#base)"}
                stroke="#386ae3"
              />
              <path
                d="M-118 0L0 -68L118 0L0 68Z"
                fill={i === 2 ? "url(#face)" : "#9cbbff"}
                stroke="#386ae3"
              />
              <path d="M-96 0L0 -55L96 0L0 55Z" stroke="white" strokeWidth="1.5" />
              {[0, 1, 2].map((j) => (
                <circle key={j} cx={-105 + j * 9} cy={15 + j * 5} r="2" fill="white" />
              ))}
            </g>
          ))}
          <g transform="matrix(1 .57 -1 .57 200 140)" fill="#416eef">
            {[-1, 0, 1].flatMap((x) =>
              [-1, 0, 1].map((y) => (
                <rect
                  key={x + ":" + y}
                  x={x * 26 - 10}
                  y={y * 26 - 10}
                  width="20"
                  height="20"
                  rx="3"
                  opacity={x === y ? 1 : 0.5}
                />
              )),
            )}
          </g>
          {[
            [35, 300],
            [159, 63],
            [352, 107],
            [350, 286],
            [50, 172],
            [199, 348],
          ].map(([x, y]) => (
            <circle key={x} cx={x} cy={y} r="5" fill="#4679f6" stroke="white" strokeWidth="2" />
          ))}
        </svg>
      </div>
    </section>
  );
}

function App() {
  const [{ page, delivery, calculation, profile }, open] = useState<{
    page: number; delivery?: string; calculation?: CalculationEntry; profile?: ProfileEntry;
  }>({ page: 1 });
  const [auth, setAuth] = useState<Auth>();
  const [api, setApi] = useState<Client>();
  const session = useRef(0);
  const update = useTask<void>();
  const active = pages[page].allowed && (!api || !pages[page].allowed(api)) ? 1 : page;
  function verify(id: string) {
    open({ page: 2, delivery: id });
  }
  function calculate(entry: CalculationEntry) {
    open({ page: 3, calculation: entry });
  }
  function compareProfiles(entry: ProfileEntry) {
    open({ page: 5, profile: entry });
  }
  function exit() {
    session.current++;
    update.clear();
    setAuth(undefined);
    setApi(undefined);
    open({ page: active });
  }
  function refresh() {
    setApi(undefined);
    open({ page: active });
    const generation = session.current;
    update.run(async () => {
      const current = await client(auth!);
      if (generation === session.current) setApi(current);
    });
  }
  return (
    <div className="layout">
      <aside>
        <div className="brand">
          <span>
            <Layers3 />
          </span>
          溯流 Suliu
        </div>
        <div className="navlabel">工作区</div>
        <nav>
          {pages.map(({ name, icon: Icon, allowed }, i) => (!allowed || (api && allowed(api))) && (
            <button key={i} className={i === active ? "active" : ""} onClick={() => open({ page: i })}>
              <Icon />
              {name}
            </button>
          ))}
        </nav>
        <div className="sidefoot">
          <a href="../docs" target="_blank" rel="noreferrer">
            接口文档 <ArrowUpRight />
          </a>
          {auth && (
            <button onClick={exit}>
              <LogOut />
              切换身份或范围
            </button>
          )}
        </div>
      </aside>
      <main>
        <header>
          <div className="inline">
            工作台 <ChevronRight />
            <strong>{pages[active].name}</strong>
          </div>
          {auth ? (
            <div className="inline">
              <span className="scope">
                <i />
                {auth.domain}
              </span>
              <span>用途 · {auth.purpose}</span>
              <button className="icon" title="刷新范围" disabled={update.busy} onClick={refresh}>
                <RefreshCw />
              </button>
            </div>
          ) : (
            <span className="scope">未连接</span>
          )}
        </header>
        <article>
          <h1>{pages[active].name}</h1>
          <p className="subtitle">{pages[active].sub}</p>
          {!auth ? (
            <Connection
              connect={(a, c) => {
                setAuth(a);
                setApi(c);
              }}
            />
          ) : (
            <>
              {update.status}
              {api && (
                <div key={session.current}>
                  {active === 0 && <Intake api={api} />}
                  {active === 1 && <Explore api={api} verify={verify} calculate={calculate} compareProfiles={compareProfiles} />}
                  {active === 2 && <Govern api={api} initial={delivery ?? ""} compareProfiles={compareProfiles} />}
                  {active === 3 && <Calculate api={api} verify={verify} entry={calculation} />}
                  {active === 4 && <Operations api={api} verify={verify} calculate={calculate} />}
                  {active === 5 && <Analysis api={api} verify={verify} initial={profile} />}
                </div>
              )}
            </>
          )}
        </article>
      </main>
    </div>
  );
}
createRoot(document.getElementById("root")!).render(<App />);
