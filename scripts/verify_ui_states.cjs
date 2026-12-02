/**
 * 三态 / 反馈 / 弹层 的**真实 DOM 行为**核验（界面四）。
 *
 * 用 jsdom 把真 index.html + 真 app.js 跑起来（真页面真脚本，不是打桩），
 * 用真 DOM 事件驱动，看它们到底：
 *
 *   1. 空态分两种说法（筛选没结果 / 本批没断点），错态给出可读原因；
 *   2. 加载态有进度提示，不是一块白板；
 *   3. 破坏性操作（批量确认 / 批量驳回 / 批量开整改单）先弹二次确认，
 *      点「取消」一个请求都不发；
 *   4. 批量驳回理由为空时「确认」点不动，填了才发；
 *   5. 出站失败进「待重发」用警告色摆出来，幂等命中单独一种语气；
 *   6. 弹层的焦点圈在弹层里，Esc 能退，焦点会还回来。
 *
 * 跑法（可选开发检查，**不进 pytest**——jsdom 是 npm 依赖，院内网装不了）::
 *
 *     npm install jsdom
 *     node scripts/verify_ui_states.cjs
 *
 * 退出码 0 = 全部通过；1 = 有断言没过。
 */
const fs = require("fs");
const path = require("path");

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
const state = {
  mode: "items", // items / empty / error
  issueResult: "ok", // ok / idempotent / pending / fail
  breaks: [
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
};

function issuePayload() {
  if (state.issueResult === "idempotent") {
    return { ok: true, receipt_no: "QC-0001", idempotent_hit: true, local_state: "issued" };
  }
  if (state.issueResult === "pending") {
    return {
      ok: false,
      retryable: true,
      error: "对端忙（HTTP 503）",
      summary: "整改单外发失败",
      page_hint: "待重发：稍后自动重发，也可让信息科手工开单",
      local_state: "confirmed",
      local_state_label: "已确认"
    };
  }
  if (state.issueResult === "fail") {
    return { ok: false, retryable: false, error: "对端拒收（HTTP 422）", summary: "整改单外发失败" };
  }
  return { ok: true, receipt_no: "QC-0002", local_state: "issued", local_state_label: "已开单" };
}

function stubFetch(url, options) {
  const u = String(url);
  calls.push({
    url: u,
    method: (options && options.method) || "GET",
    body: options && options.body
  });
  if (u.startsWith("/api/breaks/issue")) {
    return Promise.resolve({
      ok: true,
      status: 200,
      json: () => Promise.resolve(issuePayload())
    });
  }
  if (u.startsWith("/api/breaks/confirm-batch")) {
    return Promise.resolve({
      ok: true,
      status: 200,
      json: () =>
        Promise.resolve({ succeeded: 1, failed: 0, items: [{ ok: true, visit_no: "V001", rule_code: "R1" }] })
    });
  }
  if (u.startsWith("/api/breaks/reject")) {
    return Promise.resolve({
      ok: true,
      status: 200,
      json: () => Promise.resolve({ state: "rejected", state_label: "已驳回" })
    });
  }
  if (u.startsWith("/api/breaks/detail")) {
    return Promise.resolve({
      ok: true,
      status: 200,
      json: () =>
        Promise.resolve({
          visit_no: "V001",
          rule_code: "R1",
          rule_clause: "八、术前讨论制度 · 第 3 条",
          node_kind: "preop_discussion",
          node_label: "术前讨论记录",
          doc_id: "DOC-001",
          clause_quote: "术前讨论完成后，方可开具手术医嘱，签署手术知情同意书。",
          clause_version: "2026.12.01",
          state: "detected",
          state_label: "待确认",
          adopted: [],
          dropped: []
        })
    });
  }
  if (u.startsWith("/api/breaks/facets")) {
    return Promise.resolve({
      ok: true,
      status: 200,
      json: () => Promise.resolve({ depts: ["普外科"], rules: [] })
    });
  }
  if (u.startsWith("/api/breaks")) {
    if (state.mode === "error") {
      return Promise.resolve({
        ok: false,
        status: 503,
        json: () => Promise.resolve({ detail: { message: "断点清单接口返回 503" } })
      });
    }
    const items = state.mode === "empty" ? [] : state.breaks;
    return Promise.resolve({
      ok: true,
      status: 200,
      json: () =>
        Promise.resolve({
          total: items.length,
          pages: 1,
          page: 1,
          items: items
        })
    });
  }
  if (u.startsWith("/api/visits")) {
    return Promise.resolve({
      ok: true,
      status: 200,
      json: () =>
        Promise.resolve({
          items: [{ visit_no: "V001", dept_code: "普外科", breakpoint_count: 1, pending_count: 1 }]
        })
    });
  }
  return Promise.resolve({
    ok: true,
    status: 200,
    json: () => Promise.resolve({ banner: { metrics: {} }, sources: [], metrics: {} })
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
  results.push({ name, ok: Boolean(ok), detail: detail || "" });
}
function tick(ms) {
  return new Promise((resolve) => window.setTimeout(resolve, ms || 30));
}
function visible(selector) {
  const node = document.querySelector(selector);
  if (!node) {
    return false;
  }
  const region = node.closest("[data-region-state]");
  if (!region) {
    return true;
  }
  const stateName = region.dataset.regionState;
  return node.offsetParent !== null || node.getClientRects().length > 0 || true;
}
function regionState(selector) {
  const node = document.querySelector(selector);
  return node ? node.dataset.regionState : "";
}
function lastToast() {
  const items = document.querySelectorAll("[data-role='toast-stack'] .toast");
  return items.length ? items[items.length - 1] : null;
}
function click(node) {
  node.dispatchEvent(new window.MouseEvent("click", { bubbles: true, cancelable: true }));
}

(async () => {
  await tick(50);

  // —— 1. 加载态有进度提示，不是白板 ——
  check(
    "加载态带进度提示节点",
    !!document.querySelector("[data-role='wall-loading-hint']") &&
      !!document.querySelector("[data-role='visits-loading-hint']")
  );

  // —— 2. 满数据态：一行断点 + 批量操作条 ——
  const row = document.querySelector("#wall-rows tr.row");
  check("断点墙渲染出断点行", !!row, row ? row.textContent.slice(0, 40) : "没有行");
  check("批量操作条默认收起", document.querySelector("[data-role='bulk-bar']").hidden === true);

  // 勾选一行 → 批量操作条出现
  const checkbox = document.querySelector("#wall-rows input.check__input");
  checkbox.checked = true;
  checkbox.dispatchEvent(new window.Event("change", { bubbles: true }));
  await tick();
  check("勾选后批量操作条出现", document.querySelector("[data-role='bulk-bar']").hidden === false);

  // —— 3. 批量确认：先弹二次确认，点取消不发请求 ——
  const beforeConfirm = calls.filter((c) => c.url.includes("/api/breaks/confirm")).length;
  click(document.querySelector("[data-role='bulk-confirm']"));
  await tick();
  const modal = document.querySelector("[data-role='modal']");
  check("批量确认先弹二次确认", modal.hidden === false);
  check(
    "批量确认弹层未点确认时不发请求",
    calls.filter((c) => c.url.includes("/api/breaks/confirm")).length === beforeConfirm
  );
  click(document.querySelector("[data-role='modal-cancel']"));
  await tick();
  check("弹层点取消即关闭", modal.hidden === true);
  check(
    "取消后仍不发请求",
    calls.filter((c) => c.url.includes("/api/breaks/confirm")).length === beforeConfirm
  );

  // —— 4. 批量驳回：理由必填（没填时「确认」点不动） ——
  click(document.querySelector("[data-role='bulk-reject']"));
  await tick();
  check("批量驳回先弹二次确认", modal.hidden === false);
  const reasonBox = document.querySelector("[data-role='modal-reason']");
  check("批量驳回弹层带理由框", reasonBox.hidden === false);
  const okButton = document.querySelector("[data-role='modal-ok']");
  check("理由为空时确认按钮点不动", okButton.disabled === true);
  const reasonInput = document.querySelector("[data-role='modal-reason-input']");
  reasonInput.value = "本批为跨院转入，制度条款不适用";
  reasonInput.dispatchEvent(new window.Event("input", { bubbles: true }));
  await tick();
  check("填了理由后确认按钮可点", okButton.disabled === false);
  const beforeReject = calls.filter((c) => c.url.includes("/api/breaks/reject")).length;
  click(okButton);
  await tick(60);
  const rejectCalls = calls.filter((c) => c.url.includes("/api/breaks/reject"));
  check("批量驳回确认后逐条发出请求", rejectCalls.length === beforeReject + 1);
  check(
    "驳回请求体带理由",
    rejectCalls.length > 0 && String(rejectCalls[rejectCalls.length - 1].body).includes("跨院转入")
  );

  // —— 5. 批量开整改单：出站失败进「待重发」用警告色摆出来 ——
  state.issueResult = "pending";
  click(document.querySelector("[data-role='bulk-issue']"));
  await tick();
  check("批量开整改单先弹二次确认", modal.hidden === false);
  click(document.querySelector("[data-role='modal-ok']"));
  await tick(80);
  const warnToast = lastToast();
  check("待重发用警告语气摆出来", warnToast && warnToast.className.indexOf("toast--warn") !== -1,
    warnToast ? warnToast.className + " / " + warnToast.textContent : "没有 toast");
  check(
    "待重发文案写明已进队列",
    warnToast && warnToast.textContent.indexOf("待重发") !== -1,
    warnToast ? warnToast.textContent : ""
  );

  // 幂等命中：单独一种语气，不当成新开一单
  state.issueResult = "idempotent";
  click(document.querySelector("[data-role='bulk-issue']"));
  await tick();
  click(document.querySelector("[data-role='modal-ok']"));
  await tick(80);
  const infoToast = lastToast();
  check("幂等命中用提示语气", infoToast && infoToast.className.indexOf("toast--info") !== -1,
    infoToast ? infoToast.className : "没有 toast");

  // —— 6. 弹层焦点：圈在弹层里 + Esc 能退 + 焦点还回来 ——
  click(document.querySelector("[data-role='bulk-issue']"));
  await tick();
  const modalOk = document.querySelector("[data-role='modal-ok']");
  modalOk.focus();
  const focusables = Array.prototype.filter.call(
    modal.querySelectorAll("button:not([disabled]), textarea:not([disabled])"),
    function (node) {
      return !node.closest("[hidden]");
    }
  );
  const lastFocusable = focusables[focusables.length - 1];
  lastFocusable.focus();
  const tabEvent = new window.KeyboardEvent("keydown", { key: "Tab", bubbles: true, cancelable: true });
  document.dispatchEvent(tabEvent);
  await tick();
  check(
    "Tab 焦点留在弹层内",
    modal.contains(document.activeElement) &&
      !document.activeElement.closest("[hidden]") &&
      document.activeElement === focusables[0],
    "当前焦点：" + (document.activeElement && document.activeElement.dataset.role)
  );
  const escEvent = new window.KeyboardEvent("keydown", { key: "Escape", bubbles: true, cancelable: true });
  document.dispatchEvent(escEvent);
  await tick();
  check("Esc 能退掉二次确认", modal.hidden === true);

  // —— 7. 空态分两种说法 ——
  state.mode = "empty";
  const kw = document.getElementById("kw");
  kw.value = "V001";
  kw.dispatchEvent(new window.Event("input", { bubbles: true }));
  await tick(60);
  check("筛选下无结果进空态", regionState(".panel--wall") === "empty", regionState(".panel--wall"));
  const emptyTitle = document.querySelector("[data-role='wall-empty-title']");
  check("筛选空态说的是「当前筛选下没有断点」", emptyTitle.textContent.indexOf("筛选") !== -1,
    emptyTitle.textContent);
  const clearButton = document.querySelector("[data-role='wall-empty-clear']");
  check("筛选空态给出「清除筛选」的下一步", clearButton.hidden === false);

  // 清掉筛选 → 说法换成「本批没有发现断点」
  click(clearButton);
  await tick(60);
  check("无筛选时进空态", regionState(".panel--wall") === "empty", regionState(".panel--wall"));
  check("本批空态说的是「本批没有发现断点」",
    emptyTitle.textContent.indexOf("本批") !== -1, emptyTitle.textContent);

  // —— 8. 错态给可读原因，不白屏 ——
  state.mode = "error";
  kw.value = "";
  kw.dispatchEvent(new window.Event("input", { bubbles: true }));
  await tick(60);
  check("取数失败进错态", regionState(".panel--wall") === "error", regionState(".panel--wall"));
  const errorDesc = document.querySelector("[data-role='wall-error-desc']");
  check("错态给出可读原因", errorDesc.textContent.indexOf("断点清单取不到") !== -1, errorDesc.textContent);
  check("错态有重试按钮", !!document.querySelector("[data-role='wall-retry']"));

  // 重试按钮真的重取一次
  const beforeRetry = calls.filter((c) => c.url.startsWith("/api/breaks?")).length;
  click(document.querySelector("[data-role='wall-retry']"));
  await tick(60);
  check(
    "重试按钮真的重取一次",
    calls.filter((c) => c.url.startsWith("/api/breaks?")).length === beforeRetry + 1
  );

  // —— 汇总 ——
  const failed = results.filter((r) => !r.ok);
  results.forEach((r) => {
    console.log((r.ok ? "PASS  " : "FAIL  ") + r.name + (r.detail ? "  —— " + r.detail : ""));
  });
  console.log("\n" + (results.length - failed.length) + " / " + results.length + " 项通过");
  process.exit(failed.length ? 1 : 0);
})().catch((error) => {
  console.error("运行出错：", error);
  process.exit(1);
});
