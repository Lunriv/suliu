const { chromium } = require("playwright");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const options = JSON.parse(fs.readFileSync(0, "utf8"));
const { base, domain = "A", token = "user", purpose = "use" } = options;

async function run(browser, callback) {
  const page = await browser.newPage({ viewport: { width: 1280, height: 920 } });
  page.setDefaultTimeout(10000);
  const receipts = {};
  const errors = [];
  const calls = [];
  page.on("pageerror", (error) => errors.push(String(error)));
  page.on("request", (r) => {
    if (r.url().includes("/api/v1/")) calls.push([r.method(), new URL(r.url()).pathname]);
  });
  const click = (name) => page.getByRole("button", { name, exact: true }).last().click();
  const field = (name) => page.getByLabel(name, { exact: true }).and(page.locator("input, select, textarea"));
  const text = (name) => page.getByText(name, { exact: true });
  const fill = (name, value) => field(name).fill(value);
  const choose = (name, value) => field(name).selectOption(value);
  const sent = async (name, endpoint) => {
    const result = page.waitForResponse((r) => new URL(r.url()).pathname.endsWith("/api/v1/" + endpoint));
    await click(name);
    const response = await result;
    const data = await response.json();
    assert(response.ok(), JSON.stringify({ name, status: response.status(), data, body: response.request().postDataJSON() }));
    return data;
  };
  async function layouts(tag, focus) {
    for (const width of [320, 768, 390, 1280]) {
      await page.setViewportSize({ width, height: 920 });
      const overflow = await page.evaluate(() => {
        if (document.documentElement.scrollWidth <= innerWidth) return [];
        return [...document.querySelectorAll("body *")].filter((node) => node.getBoundingClientRect().right > innerWidth)
          .slice(0, 8).map((node) => [node.tagName, node.className, node.getBoundingClientRect().right]);
      });
      assert.deepEqual(overflow, [], tag + " at " + width + " · " + JSON.stringify(overflow));
      const clipped = await page.evaluate((checkFields) => {
        const targets = document.querySelectorAll(checkFields ? ".studio input, .ref code, .scroll" : ".scroll");
        return [...targets].filter((node) => {
          if (!node.getClientRects().length) return false;
          if (node.matches("input") && !/^[\da-f]{8}(-[\da-f]{4}){3}-[\da-f]{12}$/i.test(node.value)) return false;
          return node.clientWidth && node.scrollWidth > node.clientWidth + 1;
        }).map((node) => [node.getAttribute("aria-label") ?? node.tagName, node.clientWidth, node.scrollWidth]);
      }, width === 390 || width === 1280);
      assert.deepEqual(clipped, [], tag + " at " + width + " · " + JSON.stringify(clipped));
      if (process.env.P3_CAPTURE && (width === 390 || width === 1280)) {
        await page.evaluate(() => scrollTo({ top: 0, behavior: "instant" }));
        await page.screenshot({ path: process.env.P3_CAPTURE + "/" + tag + "-" + width + ".png", fullPage: true });
        if (focus) {
          await focus.first().evaluate(async (node) => {
            window.scrollBy({ top: node.getBoundingClientRect().top - 40, behavior: "instant" });
            await new Promise((done) => requestAnimationFrame(() => requestAnimationFrame(done)));
          });
          await page.screenshot({ path: process.env.P3_CAPTURE + "/" + tag + "-detail-" + width + ".png" });
        }
      }
    }
  }
  async function connect(identity, scope = purpose) {
    for (const [key, value] of Object.entries({ domain, token: identity, purpose: scope }))
      await page.locator('[name="' + key + '"]').fill(value);
    await click("进入工作台");
  }
  try {
    await page.goto(base + "/workbench/");
    await connect(token);
    await callback({ ...options, page, calls, receipts, click, field, text, fill, choose, sent, layouts, connect });
    assert.deepEqual(errors, []);
    process.stdout.write(JSON.stringify(receipts));
  } catch (error) {
    console.error(JSON.stringify({ errors, calls: calls.slice(-4), alerts: await page.getByRole("alert").allTextContents() }));
    throw error;
  }
}

module.exports = (callback) => (async () => {
  const browser = await chromium.launch({ headless: true });
  try { await run(browser, callback); } finally { await browser.close(); }
})().catch((error) => { console.error(error); process.exitCode = 1; });
