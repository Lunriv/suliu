// 验收方通过独立进程提供预期。页面本身只访问同源公开协议。
const { chromium } = require("playwright");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const { base, cases } = JSON.parse(fs.readFileSync(0, "utf8"));
const root = new URL(base.replace(/\/?$/, "/"));
async function checkCell(cell, x) {
  if (Array.isArray(x) && x.length) {
    const children = cell.locator(":scope > ol > li");
    assert.equal(await children.count(), x.length);
    for (const [i, v] of x.entries()) await checkCell(children.nth(i), v);
  } else if (x && typeof x === "object" && !Array.isArray(x) && Object.keys(x).length) {
    const children = cell.locator(":scope > dl > div");
    for (const child of await children.all()) {
      const key = await child.locator(":scope > dt").textContent();
      await checkCell(child.locator(":scope > dd"), Object.hasOwn(x, key) ? x[key] : undefined);
    }
    for (const key of Object.keys(x))
      assert.ok((await children.locator(":scope > dt").allTextContents()).includes(key));
  } else
    assert.equal(
      await cell.textContent(),
      x === undefined
        ? "缺键"
        : x === null
          ? "显式空"
          : x === ""
            ? "空字符串"
            : typeof x === "object"
              ? JSON.stringify(x)
              : String(x),
    );
}
async function run(browser) {
  const page = await browser.newPage({ viewport: { width: 1440, height: 960 } });
  page.setDefaultTimeout(5500);
  const errors = [];
  page.on("pageerror", (e) => errors.push(e.message));
  page.on("request", (req) => {
    const url = new URL(req.url());
    if (
      url.origin !== root.origin ||
      !url.pathname.startsWith(root.pathname) ||
      !/^(workbench\/|openapi\.json$|api\/v1\/)/.test(url.pathname.slice(root.pathname.length))
    )
      errors.push(url.pathname);
  });
  const button = (name) => page.getByRole("button", { name, exact: true });
  const click = (name) => button(name).last().click();
  const fill = (name, v) => page.locator('[name="' + name + '"]').fill(String(v));
  const text = async (s) => page.getByText(s, { exact: false }).first().waitFor();
  const capture = async (name) => {
    if (process.env.P1_CAPTURE)
      await page.screenshot({ path: process.env.P1_CAPTURE + "/" + name + ".png", fullPage: true });
  };
  async function connect(domain, token = "user", purpose = "use") {
    if (await button("切换身份或范围").count()) await click("切换身份或范围");
    assert.equal(await page.locator(".results,.notice,.item").count(), 0);
    await fill("domain", domain);
    await fill("purpose", purpose);
    await fill("token", token);
    await click("进入工作台");
    await button("切换身份或范围").waitFor();
  }
  async function act(name, path, status = 200) {
    const pending = page.waitForResponse((r) => new URL(r.url()).pathname.endsWith(path));
    await click(name);
    const response = await pending;
    const body = await response.json();
    assert.equal(response.status(), status, JSON.stringify(body));
    return body;
  }
  const query = async () => {
    const response = await act("运行查询", "/queries");
    await page.locator(".results code").waitFor();
    return response;
  };
  const results = [];
  try {
    await page.goto(new URL("workbench/", root).href);
    await button("进入工作台").waitFor();
    await capture("login");
    for (const c of cases) {
      await connect(c.domain);
      const docs = await page.getByRole("link", { name: "接口文档" }).evaluate((link) => link.href);
      assert.equal(docs, new URL("docs", root).href);
      const pageSpec = await page.request.get(docs);
      assert.equal(pageSpec.status(), 200);
      assert.ok((await pageSpec.text()).includes(new URL("openapi.json", root).pathname));
      await click("数据探索");
      await page.getByTitle(c.ref, { exact: true }).click();
      await button("运行查询").waitFor();
      if (c.domain === "A") {
        assert.equal(await page.locator(".column option").filter({ hasText: "tag" }).count(), 0);
        assert.match(await page.getByLabel("允许的筛选条件").textContent(), /tag/);
      }
      const r = await query();
      const { deliveryRef, ...actual } = r,
        { deliveryRef: old, ...prior } = c.reply;
      assert.notEqual(deliveryRef, old);
      assert.deepEqual(actual, prior);
      assert.deepEqual(r.result, c.expected);
      results.push(deliveryRef);
      const rows = page.locator(".results tbody tr");
      assert.equal(await rows.count(), c.expected.length);
      for (const [i, value] of c.expected.entries()) {
        const cells = rows.nth(i).locator("td[data-output]");
        assert.equal(await cells.count(), Object.keys(prior.descriptor.fields).length);
        for (const cell of await cells.all()) {
          const k = await cell.getAttribute("data-output");
          await checkCell(cell, Object.hasOwn(value, k) ? value[k] : undefined);
        }
      }
      await capture(c.domain);
      await page.setViewportSize({ width: 390, height: 844 });
      await capture(c.domain + "-mobile");
      assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth));
      await page.setViewportSize({ width: 1440, height: 960 });
      if (c.domain === "A") {
        await page.getByLabel("返回上限").fill("1");
        assert.equal((await query()).truncated, true);
        await text("无序前缀不可复现");
        await page.getByLabel("返回上限").fill("");
        await page.getByLabel("允许的筛选条件").selectOption("0");
        const filtered = await query();
        assert.deepEqual(filtered.result, [c.expected[0]]);
        c.filtered = filtered.deliveryRef;
      }
      if (c.counts) {
        // 仅保留标量列，显式消重后再独立核对空集。
        for (const column of (await page.locator(".column").all()).reverse()) {
          const key = await column.locator("input").inputValue();
          if (["array", "object"].includes(prior.descriptor.fields[key].value.type))
            await column.getByTitle("移除字段").click();
        }
        await page.getByLabel("消重").check();
        const unique = await query();
        assert.equal(unique.result.length, c.counts.distinct);
        assert.equal(await rows.count(), c.counts.distinct);
        await page.getByLabel("消重").uncheck();
        await page.getByLabel("允许的筛选条件").selectOption("0");
        const empty = await query();
        assert.equal(empty.result.length, c.counts.empty);
        assert.equal(empty.truncated, false);
        await text("查询成功，结果为空");
        c.filtered = empty.deliveryRef;
      }
      await click("查证交付");
      await click("交付查证");
      await text("平台已发 · 对方签收未知");
      assert.equal(await page.locator(".notice code").textContent(), c.filtered || deliveryRef);
    }
    if (cases.length === 2) await known();
    assert.deepEqual(errors, []);
    process.stdout.write(JSON.stringify(results));
  } catch (e) {
    console.error(errors, (await page.locator("body").innerText()).slice(-850));
    throw e;
  }
  async function known() {
    const [a, b] = cases;
    const setup = async (path, body) => {
      const res = await page.request.post(new URL("api/v1/grants" + path, root).href, {
        headers: { Authorization: "Bearer admin" },
        data: {
          domain: "A",
          purpose: "manage",
          scope: ["definition"],
          expectedRevision: null,
          ...body,
        },
      });
      assert.ok(res.ok(), await res.text());
    };
    const grant = (kind, ref, actions) =>
      setup("", {
        grant: {
          subject: "owner",
          actor: "owner",
          role: "member",
          target: { kind, ref },
          permissions: { actions },
          purpose: "register",
          validFrom: new Date(Date.now() - 60000).toISOString(),
          validUntil: new Date(Date.now() + 3600000).toISOString(),
        },
      });
    const revision = page.getByLabel("修订引用", { exact: true });
    await connect("A", "owner", "register");
    await click("模型与接入");
    for (const [k, v] of Object.entries({
      namespace: "web",
      shortKey: "v",
      label: "检查",
      grain: "row",
    }))
      await fill(k, v);
    await page.getByLabel("字段键 1").fill("key / .");
    await click("预览结构");
    const model = await act("登记定义", "/definitions", 201);
    await text("草稿 · 第 1 版");
    await grant("revision", model.revision, ["issue", "describe_revision", "compare", "bind"]);
    await grant("definition", model.definition, ["revise"]);
    await page.getByTitle("刷新范围").click();
    await click("修订与签发");
    await revision.fill(model.revision);
    await click("查看修订");
    await text("草稿 · 第 1 版");
    await fill("review", "approved");
    await act("签发修订", "/issuances");
    await text("已签发 · 第 1 版");
    await click("查看修订");
    await click("以此版编辑修订");
    const revising = page.getByLabel("修订已有定义");
    await revising.uncheck();
    assert.equal(await page.locator('[name="namespace"]').inputValue(), "");
    assert.equal(await page.locator('[name="shortKey"]').inputValue(), "");
    await fill("namespace", "another");
    await fill("shortKey", "draft");
    await revising.check();
    assert.equal(await page.locator('[name="def"]').inputValue(), model.definition);
    assert.equal(await page.locator('[name="previous"]').inputValue(), model.revision);
    await fill("semantic", "2");
    await page.getByLabel("字段类型 1").selectOption("boolean");
    const revised = await act("提交修订", "/revisions", 201);
    await grant("revision", revised.revision, ["issue", "compare", "describe_revision"]);
    await click("修订与签发");
    await revision.fill(revised.revision);
    await fill("reader", model.revision);
    assert.ok((await act("比较读取兼容性", "/comparisons")).length);
    await fill("review", "approved");
    await fill("previous", model.revision);
    await act("签发修订", "/issuances");
    await revision.fill(model.revision);
    await click("查看修订");
    await text("历史版 · 第 1 版");
    await click("来源登记");
    await fill("ref", "web");
    await fill("contract", a.binding.contractRevision);
    await act("来源登记", "/sources", 201);
    await connect("A", "owner", "send");
    await click("模型与接入");
    await click("提交批次");
    await fill("ref", a.binding.source);
    await fill("version", 1);
    await fill("members", "[]");
    await fill("count", 0);
    await act("提交批次", "/submissions", 201);
    await text("已收 0 条 · 有效 0 条 · 完整覆盖");
    // 同一来源显式区分未知覆盖、部分覆盖与拒绝。大整数词法应原样发出。
    const input = JSON.stringify([{ ...a.expected[0], tag: "a" }]).replace(
      '"9007199254740993"',
      "9007199254740993",
    );
    await fill("members", input);
    await fill("count", "");
    await act("提交批次", "/submissions", 201);
    await text("覆盖待核");
    await fill("count", 2);
    await act("提交批次", "/submissions", 201);
    await text("部分覆盖");
    await fill("members", input.replace('"20.00"', "20.00"));
    assert.equal((await act("提交批次", "/submissions", 422)).reason, "exact_string_required");
    await text("精确小数请用字符串提交");
    await fill("count", 1);
    await fill("members", input);
    const item = await act("提交批次", "/submissions", 201);
    assert.equal(item.validCount, 1);
    const fields = [["id"]];
    await setup("", {
      grant: {
        subject: "user",
        actor: "user",
        role: "member",
        target: { kind: "submission", ref: item.submission },
        permissions: {
          describe: fields,
          read: fields,
          project: fields,
          disclose: fields,
          recipient: "user",
        },
        purpose: "direct",
        validFrom: new Date(Date.now() - 60000).toISOString(),
        validUntil: new Date(Date.now() + 3600000).toISOString(),
      },
    });
    await click("批次对账");
    await fill("ref", a.ref);
    await act("批次对账", "/" + a.ref);
    await text("已收 2 条 · 有效 2 条");
    await connect("A", "user", "direct");
    await click("数据探索");
    await text("无列举权限");
    await page.getByLabel("切面引用").fill(item.submission);
    await click("读取能力");
    assert.deepEqual((await query()).result, [{ id: a.expected[0].id }]);
    assert.equal(await button("查证交付").count(), 0);
    await connect("A", "viewer");
    await click("数据探索");
    await text("无列举权限");
    await page.getByLabel("切面引用").fill(a.ref);
    await click("读取能力");
    await text("仅可查看说明");
    assert.equal(await button("运行查询").count(), 0);
    await click("模型与接入");
    await text("当前范围没有开放模型或接入操作");
    await connect("A", "viewer", "govern");
    await click("追溯与治理");
    await page.getByLabel("交付引用").fill(a.filtered);
    await click("血缘追溯");
    await text("命中 1 笔");
    await page.getByLabel("起点").selectOption("submission");
    await page.getByLabel("提交引用").fill(a.ref);
    await fill("path", '["tag"]');
    const history = await act("血缘追溯", "/lineage-queries");
    assert.deepEqual(
      history.items.map((i) => i.deliveryRef),
      [a.filtered],
    );
    await click("发起撤回");
    await page.getByLabel("提交引用").fill(a.ref);
    await fill("path", '["tag"]');
    await fill("order", "instruction");
    await fill("time", "2025-01-01T00:00");
    await page.getByRole("checkbox").check();
    const { withdrawalRef } = await act("确认停供", "/withdrawals", 201);
    await text("已阻断 · 历史交付待清查");
    await click("撤回清查");
    await page.getByLabel("撤回引用").fill(withdrawalRef);
    await click("撤回清查");
    await text("已阻断 · 外部处置未证 1 笔");
    await capture("inventory");
    await connect("A");
    await click("数据探索");
    await page.getByTitle(a.ref).click();
    await query();
    await setup("/" + a.grant + "/changes", {
      expectedRevision: a.grant,
      permissions: { actions: ["verify_delivery"], describe: [["id"]] },
    });
    await act("运行查询", "/queries", 403);
    await text("已移除上次预览");
    assert.equal(await page.locator(".results,.column").count(), 0);
    // 仅延缓真实请求，让切换上下文先完成。
    let release;
    const gate = new Promise((resolve) => {
      release = resolve;
    });
    await page.route(
      "**/capabilities?**",
      async (route) => {
        await gate;
        await route.continue();
      },
      { times: 1 },
    );
    const started = page.waitForRequest("**/capabilities?**");
    await page.getByTitle("刷新范围").click();
    await started;
    await connect("B");
    await page.getByTitle(b.ref).waitFor();
    const done = page.waitForResponse("**/capabilities?**");
    release();
    await (await done).finished();
    await page.evaluate(
      () => new Promise((r) => requestAnimationFrame(() => requestAnimationFrame(r))),
    );
    assert.equal(await page.getByTitle(b.ref).count(), 1);
    assert.equal(await page.getByTitle(a.ref).count(), 0);
  }
}
(async () => {
  const browser = await chromium.launch({ headless: true });
  try {
    await run(browser);
  } finally {
    await browser.close();
  }
})().catch((e) => {
  console.error(e);
  process.exitCode = 1;
});
