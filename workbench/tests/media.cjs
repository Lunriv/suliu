const assert = require("node:assert/strict");
const session = require("./session.cjs");

session(async ({ ref, page, receipts, click, text, field, fill, choose, sent, layouts }) => {
  await click("检索与分析");
  await fill("检索对象引用", ref);
  await fill("文本路径", "body");
  await fill("检索内容", "edge");
  await text("原件定位、切分与版本").click();
  const impact = field("查看更正影响");
  for (const kind of ["image", "audio", "video"]) {
    await choose("媒体标注", kind);
    assert(!(await impact.isChecked()));
    await fill("原件引用路径", "asset");
    const image = kind === "image";
    if (image) {
      await fill("左边界路径", "left");
      await fill("右边界路径", "right");
      await fill("上边界路径", "top");
      await fill("下边界路径", "bottom");
    } else {
      await fill("起始毫秒路径", "left");
      await fill("结束毫秒路径", "right");
    }
    await impact.check();
    assert.equal(await field("更正范围").inputValue(), "media");
    await fill("获准记录位置", "0");
    if (image) {
      await fill("更正左边界（像素）", "10");
      await fill("更正上边界（像素）", "0");
      await fill("更正右边界（像素）", "20");
      await fill("更正下边界（像素）", "10");
    } else {
      await fill("起点（毫秒）", "10");
      await fill("终点（毫秒）", "20");
      await fill("替换后时长（毫秒）", kind === "audio" ? "10" : "0");
    }
    const request = page.waitForRequest((r) => r.url().endsWith("/queries"));
    const result = receipts[kind] = await sent("检索并返回", "queries");
    assert.deepEqual((await request).postDataJSON().change, image
      ? { kind, record: 0, box: [10, 0, 20, 10] }
      : { kind, record: 0, start: 10, end: 20, replacementLength: kind === "audio" ? 10 : 0 });
    assert.equal(result.result[0].location.media.kind, kind);
    await text(kind === "video" ? "受影响单元 · 1、2" : "受影响单元 · 1").waitFor();
    if (!image) continue;
    await layouts("media", text("受影响单元 · 1"));
    await fill("预期检索版本", result.build);
    await choose("更正范围", "text");
    assert.equal(await field("预期检索版本").inputValue(), "");
    assert.equal(await field("获准记录位置").inputValue(), "");
    assert.equal(await text("受影响单元 · 1").count(), 0);
    await fill("获准记录位置", "0");
    await fill("起点（含）", "0");
    await fill("终点（不含）", "1");
    await fill("替换后字符数", "1");
    await fill("预期检索版本", result.build);
    const reply = await sent("检索并返回", "queries");
    assert.deepEqual(reply.affectedUnits, [0]);
    assert.equal(reply.build, result.build);
  }
});
