/**
 * 证据抽屉与人工动作的**真实 DOM 行为**核验。
 *
 * 用 jsdom 把真 index.html + 真 app.js 跑起来（不是打桩，是真页面真脚本），
 * 用真 DOM 事件驱动三个动作，看它们到底发不发请求、弹不弹二次确认、
 * 理由空不空拦不拦、403 提不提示。
 *
 * 跑法（可选开发检查，**不进 pytest**——jsdom 是 npm 依赖，院内网装不了）::
 *
 *     npm install jsdom
 *     node scripts/verify_drawer_behavior.cjs
 *
 * 退出码 0 = 全部通过；1 = 有断言没过。
 */
const fs = require("fs");
const path = require("path");
// jsdom 是**可选的**开发检查依赖（不在生产依赖里）：
//   npm install jsdom   或   npm i --prefix /tmp/jsdomtest jsdom
// 装不上就跳过这条核验（生产与 pytest 都不依赖它）。
function loadJsdom() {
  const candidates = [
    "jsdom",
    "/tmp/jsdomtest/node_modules/jsdom",
    path.join(__dirname, "..", "node_modules", "jsdom")
  ];
  for (const candidate of candidates) {
    try {
      return require(candidate);
    } catch (error) {
      /* 换下一个 */
    }
  }
  console.log("SKIP  未装 jsdom：npm install jsdom 后重跑（可选开发检查，不影响 pytest）");
  process.exit(0);
}
const { JSDOM } = loadJsdom();

const ROOT = path.resolve(__dirname, "..");
const html = fs.readFileSync(path.join(ROOT, "src/csqc/web/static/index.html"), "utf8");
const appJs = fs.readFileSync(path.join(ROOT, "src/csqc/web/static/app.js"), "utf8");

const calls = [];
const detailPayload = {
  visit_no: "V001",
  rule_code: "R1",
  rule_clause: "八、术前讨论制度 · 第 3 条",
  node_kind: "preop_discussion",
  node_label: "术前讨论记录",
  doc_id: "DOC-001",
  doc_time: "2026-11-28 09:30:00",
  expected_time_field: "doc_time",
  verdict: "倒挂",
  basis_clause: "「术前讨论完成后，方可开具手术医嘱。」",
  clause_quote: "术前讨论完成后，方可开具手术医嘱，签署手术知情同意书。",
  clause_version: "2026.12.01",
  basis_doc_number: "国卫医发〔2018〕8号",
  basis_title: "医疗质量安全核心制度要点（18 项全文）",
  state: "detected",
  state_label: "待确认",
  receipt_no: "",
  decided_at: "2026-11-28 10:00:00",
  adopted: [
    {
      doc_id: "DOC-001",
      node_label: "术前讨论记录",
      relation: "precedes",
      event_time: "2026-11-28 09:30:00",
      line_no: 3,
      pointer: "DOC-001 第 3 行"
    }
  ],
  dropped: [
    {
      doc_id: "DOC-002",
      node_label: "术前讨论记录",
      mask_reason: "被补记版本",
      detail: "同一环节已有当场记录，这一版是事后补记",
      line_no: 9
    }
  ]
};

let confirmStatus = 200;

function stubFetch(url, options) {
  calls.push({ url: String(url), method: (options && options.method) || "GET", body: options && options.body });
  const u = String(url);
  if (u.startsWith("/api/breaks/detail")) {
    return Promise.resolve({
      ok: true,
      status: 200,
      json: () => Promise.resolve(detailPayload)
    });
  }
  if (u.startsWith("/api/breaks/confirm")) {
    return Promise.resolve({
      ok: confirmStatus === 200,
      status: confirmStatus,
      json: () =>
        Promise.resolve(
          confirmStatus === 200
            ? { state: "confirmed", state_label: "已确认" }
            : { detail: { error: "permission_denied", message: "限 医务科、质控岗 推进；状态保持不变" } }
        )
    });
  }
  if (u.startsWith("/api/breaks/reject")) {
    return Promise.resolve({
      ok: true,
      status: 200,
      json: () => Promise.resolve({ state: "rejected", state_label: "已驳回" })
    });
  }
  if (u.startsWith("/api/breaks")) {
    return Promise.resolve({
      ok: true,
      status: 200,
      json: () =>
        Promise.resolve({
          total: 1,
          pages: 1,
          page: 1,
          items: [
            {
              visit_no: "V001",
              rule_code: "R1",
              node_kind: "preop_discussion",
              node_label: "术前讨论记录",
              doc_id: "DOC-001",
              rule_clause: "八、术前讨论制度 · 第 3 条",
              verdict: "倒挂",
              doc_time: "2026-11-28 09:30:00",
              state: "detected",
              state_label: "待确认",
              dept_code: "普外科"
            }
          ]
        })
    });
  }
  return Promise.resolve({
    ok: true,
    status: 200,
    json: () => Promise.resolve({ items: [], total: 0, pages: 1, page: 1 })
  });
}

const dom = new JSDOM(html.replace(/<script[^>]*src="[^"]*"[^>]*><\/script>/g, ""), {
  runScripts: "dangerously",
  url: "http://127.0.0.1:8765/",
  pretendToBeVisual: true,
  beforeParse(window) {
    window.fetch = stubFetch;
    window.HTMLElement.prototype.scrollIntoView = () => {};
  }
});
const { window } = dom;
const { document } = window;
window.eval(appJs);

const results = [];
function check(name, ok, detail) {
  results.push({ name, ok, detail: detail || "" });
}

function tick() {
  return new Promise((resolve) => window.setTimeout(resolve, 30));
}

(async () => {
  await tick();
  await tick();

  // —— 1. 断点墙渲染出一行 ——
  const row = document.querySelector("#wall-rows tr.row");
  check("断点墙渲染出断点行", !!row, row ? row.textContent.slice(0, 40) : "没有行");

  // —— 2. 点行 → 抽屉拉出并渲染依据 ——
  row.dispatchEvent(new window.MouseEvent("click", { bubbles: true }));
  await tick();
  await tick();
  const drawer = document.querySelector(".panel--drawer");
  check("抽屉被拉出", document.body.dataset.drawer === "open", document.body.dataset.drawer);
  check(
    "抽屉显示条款原文快照",
    drawer.querySelector('[data-role="drawer-quote"]').textContent.indexOf("术前讨论完成后") >= 0,
    drawer.querySelector('[data-role="drawer-quote"]').textContent
  );
  check(
    "抽屉显示采信文书与原文行号",
    drawer.querySelector('[data-role="drawer-adopted"]').textContent.indexOf("DOC-001") >= 0 &&
      drawer.querySelector('[data-role="drawer-adopted"]').textContent.indexOf("第 3 行") >= 0,
    drawer.querySelector('[data-role="drawer-adopted"]').textContent.replace(/\s+/g, " ")
  );
  check(
    "抽屉显示未采信文书与剔除原因",
    drawer.querySelector('[data-role="drawer-dropped"]').textContent.indexOf("被补记版本") >= 0,
    drawer.querySelector('[data-role="drawer-dropped"]').textContent.replace(/\s+/g, " ")
  );

  const postsBefore = calls.filter((c) => c.method === "POST").length;

  // —— 3. 点确认 → 弹二次确认，且**不发请求** ——
  drawer.querySelector('[data-role="confirm"]').dispatchEvent(
    new window.MouseEvent("click", { bubbles: true })
  );
  await tick();
  const modal = document.querySelector('[data-role="modal"]');
  check("确认弹二次确认弹层", modal && modal.hidden === false, modal ? modal.hidden : "没有弹层");
  check(
    "二次确认前不发确认请求",
    calls.filter((c) => c.method === "POST").length === postsBefore,
    "POST 数 " + calls.filter((c) => c.method === "POST").length
  );

  // —— 4. 确认弹层点「取消」→ 仍然不发请求 ——
  document.querySelector('[data-role="modal-cancel"]').dispatchEvent(
    new window.MouseEvent("click", { bubbles: true })
  );
  await tick();
  check(
    "取消后不发确认请求",
    calls.filter((c) => c.method === "POST").length === postsBefore,
    "POST 数 " + calls.filter((c) => c.method === "POST").length
  );

  // —— 5. 再点确认 → 弹层 → 点「确认」→ 这才发请求 ——
  drawer.querySelector('[data-role="confirm"]').dispatchEvent(
    new window.MouseEvent("click", { bubbles: true })
  );
  await tick();
  document.querySelector('[data-role="modal-ok"]').dispatchEvent(
    new window.MouseEvent("click", { bubbles: true })
  );
  await tick();
  await tick();
  const confirms = calls.filter((c) => c.url.startsWith("/api/breaks/confirm"));
  check("弹层确认后才发确认请求", confirms.length === 1, "confirm POST " + confirms.length);
  check("确认请求带断点四元组", confirms.length === 1 && confirms[0].body.indexOf('"doc_id":"DOC-001"') >= 0,
    confirms.length ? confirms[0].body : "");

  // —— 6. 空理由驳回 → 前端拦下，不发请求 ——
  const remark = document.getElementById("remark");
  remark.value = "   ";
  const postsBeforeReject = calls.filter((c) => c.method === "POST").length;
  drawer.querySelector('[data-role="reject"]').dispatchEvent(
    new window.MouseEvent("click", { bubbles: true })
  );
  await tick();
  const error = document.getElementById("remark-error");
  check("空理由被前端拦下（就地报错）", error && error.hidden === false, error ? error.hidden : "没有错误提示");
  check(
    "空理由不发驳回请求",
    calls.filter((c) => c.method === "POST").length === postsBeforeReject,
    "POST 数 " + calls.filter((c) => c.method === "POST").length
  );

  // —— 7. 写了理由再驳回 → 走弹层 → 确认后带理由发出去 ——
  remark.value = "文书时间由护士补录，与医嘱开立时点不可比";
  drawer.querySelector('[data-role="reject"]').dispatchEvent(
    new window.MouseEvent("click", { bubbles: true })
  );
  await tick();
  check("驳回也要二次确认", modal && modal.hidden === false, modal ? modal.hidden : "没有弹层");
  document.querySelector('[data-role="modal-ok"]').dispatchEvent(
    new window.MouseEvent("click", { bubbles: true })
  );
  await tick();
  await tick();
  const rejects = calls.filter((c) => c.url.startsWith("/api/breaks/reject"));
  check("驳回请求带理由发出", rejects.length === 1 && rejects[0].body.indexOf("补录") >= 0,
    rejects.length ? rejects[0].body : "");

  // —— 8. 越权（403）→ toast 摆出服务端原文 ——
  confirmStatus = 403;
  drawer.querySelector('[data-role="confirm"]').dispatchEvent(
    new window.MouseEvent("click", { bubbles: true })
  );
  await tick();
  document.querySelector('[data-role="modal-ok"]').dispatchEvent(
    new window.MouseEvent("click", { bubbles: true })
  );
  await tick();
  await tick();
  const toastText = document.querySelector('[data-role="toast-stack"]').textContent;
  check("越权提示摆出服务端原文", toastText.indexOf("限 医务科、质控岗 推进") >= 0, toastText.replace(/\s+/g, " "));

  let failed = 0;
  results.forEach((r) => {
    if (!r.ok) {
      failed += 1;
    }
    console.log((r.ok ? "PASS  " : "FAIL  ") + r.name + (r.detail ? "  —— " + r.detail : ""));
  });
  console.log("\n合计 " + results.length + " 项，失败 " + failed + " 项");
  process.exit(failed ? 1 : 0);
})();
