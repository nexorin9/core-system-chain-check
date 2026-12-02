/* ============================================================
 * 核心制度执行链核查系统 · 主屏脚本
 *
 * 分两段：
 *
 * 1. **骨架段**——把七种界面状态摆出来给人看：默认 / 悬停 / 按下 /
 *    焦点可见 / 禁用 / 加载 / 空与错。悬停、按下、焦点可见三态由
 *    styles.css 的 :hover / :active / :focus-visible 承担，本文件负责
 *    切换「加载 / 空 / 错」三态，以及禁用态的开关逻辑。
 *
 * 2. **断点墙段**——核查类产品的主界面：清单取数、筛选、排序、分页、
 *    逐条勾选与批量确认。批量确认与逐条确认走**同一套服务端确认逻辑**，
 *    逐条回执，失败项单独标出来，不吞掉。
 * ============================================================ */

(function () {
  "use strict";

  /** 允许通过 ?state=loading|ready|empty|error 切到指定状态，便于人工核对。 */
  var STATES = ["loading", "ready", "empty", "error"];

  function applyState(name) {
    if (STATES.indexOf(name) === -1) {
      name = "loading";
    }
    document.body.dataset.state = name;
  }

  function currentState() {
    return document.body.dataset.state || "loading";
  }

  /** 证据抽屉：默认收起，点断点行时拉出，关闭按钮收起。 */
  function openDrawer() {
    document.body.dataset.drawer = "open";
  }

  function closeDrawer() {
    document.body.dataset.drawer = "closed";
  }

  /**
   * 广播「当前选中的住院」。
   *
   * 断点墙与制度链图是两块独立的界面：断点墙管「这一批有哪些断点」，制度
   * 链图管「这一次住院的链条长什么样」。左栏选住院时用 DOM 事件把住院号
   * 告诉链图那块，两边不互相调用——免得一个页面改动牵动另一个。
   */
  function announceVisit(visitNo) {
    document.dispatchEvent(
      new CustomEvent("csqc:visit-selected", { detail: { visitNo: visitNo } })
    );
  }

  /**
   * 住院列表：点一次按住院筛断点。
   *
   * 用事件委托：住院清单是整段重绘的，逐个绑事件会在重绘后失效。
   * 骨架演示模式下只切高亮，不发请求。
   */
  function wireVisitList() {
    var list = document.querySelector(".panel--visits .visit-list");
    if (!list) {
      return;
    }
    list.addEventListener("click", function (event) {
      var item = event.target.closest(".visit-item");
      if (!item) {
        return;
      }
      Array.prototype.forEach.call(list.querySelectorAll(".visit-item"), function (other) {
        other.classList.remove("is-selected");
      });
      item.classList.add("is-selected");
      if (demoMode) {
        return;
      }
      wall.visitNo = item.dataset.visitNo || "";
      announceVisit(wall.visitNo);
      reloadFromFirstPage();
    });
  }

  /**
   * 驳回理由输入框：写上字就撤掉错误态。
   *
   * 空理由的拦截在 :func:`rejectCurrent` 里（点了驳回才提示，不是一上来
   * 就红着脸）；这里只管「写过了」。
   */
  function wireRemarkValidation() {
    var remark = document.getElementById("remark");
    var error = document.getElementById("remark-error");
    if (!remark || !error) {
      return;
    }
    remark.addEventListener("input", function () {
      if (remark.value.trim() !== "") {
        error.hidden = true;
        remark.classList.remove("is-invalid");
      }
    });
  }

  /** 抽屉里三个人工动作按钮：确认 / 驳回 / 开整改单。 */
  function wireDrawerActions() {
    var confirmButton = document.querySelector("[data-role='confirm']");
    if (confirmButton) {
      confirmButton.addEventListener("click", confirmCurrent);
    }
    var rejectButton = document.querySelector("[data-role='reject']");
    if (rejectButton) {
      rejectButton.addEventListener("click", rejectCurrent);
    }
    var issueButton = document.querySelector("[data-role='issue']");
    if (issueButton) {
      issueButton.addEventListener("click", issueCurrent);
    }
  }

  /** 批次切换：换批次就重取断点墙与住院清单（两边必须说的是同一批）。 */
  function wireBatchSelect() {
    var select = document.getElementById("batch-select");
    if (!select) {
      return;
    }
    select.addEventListener("change", function () {
      wall.batchNo = select.value || "";
      wall.page = 1;
      wall.visitNo = "";
      loadWall();
      loadVisits();
      refreshSummary().catch(function () {});
    });
  }

  /* ============================================================
   * 批次清单：页头下拉的数据源
   *
   * 下拉里摆的是**服务端真有的批次**（跑过的核查批次 + 住院数 + 断点数），
   * 不是页面上写死的示例——写死的批次名会让质控员以为查的是上一批。
   * 取不到时下拉只剩「请选择批次」，断点墙照常显示全部批次的结果。
   * ============================================================ */

  /** 批次下拉的选项文案：批次号 + 住院数 + 断点数。 */
  function batchLabel(item) {
    var parts = [item.batch_no || "（未命名批次）"];
    if (item.visit_count !== undefined) {
      parts.push("住院 " + item.visit_count + " 例");
    }
    if (item.breakpoint_count !== undefined) {
      parts.push("断点 " + item.breakpoint_count + " 条");
    }
    return parts.join(" · ");
  }

  /** 拉一次批次清单，填进页头下拉。 */
  function loadBatches() {
    var select = document.getElementById("batch-select");
    return fetch("/api/batches", { headers: { Accept: "application/json" } })
      .then(function (response) {
        if (!response.ok) {
          throw new Error("批次清单接口返回 " + response.status);
        }
        return response.json();
      })
      .then(function (payload) {
        var items = payload.items || [];
        if (!select) {
          return items;
        }
        fillSelect(
          select,
          items.map(function (item) {
            return { value: item.batch_no, label: batchLabel(item) };
          })
        );
        var current = payload.current || "";
        if (current) {
          select.value = current;
          wall.batchNo = current;
        }
        return items;
      })
      .catch(function () {
        /* 批次清单拉不到时下拉留空，不影响断点墙照常显示 */
        return [];
      });
  }

  /* ============================================================
   * 运行摘要条：读 /api/summary，把「数据在不在、还欠多少」摆到页顶。
   *
   * 两行文案由服务端生成（取数层与 worker 共用同一份），页面只负责照抄，
   * 不自己拼句子——两处各写一份，现场看到的就会和日志对不上。
   * ============================================================ */

  /** 摘要条刷新间隔（毫秒）。 */
  var SUMMARY_INTERVAL = 10000;

  function text(role, value) {
    var node = document.querySelector("[data-role='" + role + "']");
    if (node && value !== undefined && value !== null) {
      node.textContent = String(value);
    }
  }

  /** 把运行摘要写进摘要条。 */
  function renderSummary(payload) {
    if (!payload) {
      return;
    }
    var banner = payload.banner || {};
    var metrics = banner.metrics || payload;

    text("metric-visits", metrics.visits);
    text("metric-breakpoints", metrics.breakpoints);
    text("metric-pending", metrics.pending_human);
    text("metric-issued", metrics.issued);
    text("metric-resends", metrics.pending_resends);
    text("metric-duration", metrics.duration_ms === 0 ? "—" : metrics.duration_ms + " 毫秒");
    text("metric-memory", metrics.memory_mb ? metrics.memory_mb + " MB" : "—");
    if (metrics.batch_no) {
      text("batch-summary", metrics.batch_no);
    }
    /* 页头两枚状态标：条款表版本与本批进度，都照抄服务端来的值，
     * 页面不自己拼——两处各写一份，现场看到的就会和日志对不上。 */
    if (metrics.clause_version) {
      text("clause-version", "条款表 " + metrics.clause_version);
    }
    if (metrics.batch_no) {
      text(
        "batch-state",
        "本批断点 " + (metrics.breakpoints || 0) + " 条 · 待判定 " +
          (metrics.pending_human || 0) + " 条"
      );
    } else {
      text("batch-state", "等待批次");
    }

    var okLines = banner.ok || [];
    var staleLines = banner.stale || [];
    var okText = okLines.join(" · ");
    var staleText = staleLines.join(" · ");
    text("summary-source-ok-text", okText);
    text("summary-source-stale-text", staleText);

    var okNode = document.querySelector("[data-role='summary-source-ok']");
    var staleNode = document.querySelector("[data-role='summary-source-stale']");
    if (okNode) {
      okNode.classList.toggle("is-hidden", staleText.length > 0);
    }
    if (staleNode) {
      staleNode.classList.toggle("is-visible", staleText.length > 0);
    }

    renderSources(banner.sources || []);
    renderLogHealth(metrics);
  }

  /** 数据源状态：正常 / 陈旧 / 失败 / 未配置 四种，映射到状态点与文案。 */
  var SOURCE_STATUS_TEXT = {
    ok: "正常",
    stale: "不可用，按最后快照显示",
    failed: "不可用",
    unconfigured: "未配置凭据，本轮不取数"
  };

  /** 「2026-12-02 09:30:00」→「09:30」；取不到就留空串。 */
  function shortTime(stamp) {
    if (!stamp || typeof stamp !== "string") {
      return "";
    }
    var parts = stamp.split(" ");
    if (parts.length < 2) {
      return stamp;
    }
    return parts[1].slice(0, 5);
  }

  /** 渲染数据源健康行：每个源一个状态点 + 上次成功时间。 */
  function renderSources(sources) {
    var list = document.querySelector("[data-role='summary-source-list']");
    if (!list) {
      return;
    }
    list.textContent = "";
    sources.forEach(function (source) {
      var status = SOURCE_STATUS_TEXT[source.status] ? source.status : "unconfigured";
      var item = document.createElement("li");
      item.className = "source-chip source-chip--" + status;

      var dot = document.createElement("span");
      dot.className = "source-chip__dot";
      dot.setAttribute("aria-hidden", "true");

      var name = document.createElement("span");
      name.className = "source-chip__name";
      name.textContent = source.label || source.source;
      name.title = source.source;

      var time = document.createElement("span");
      time.className = "source-chip__time num";
      if (status === "ok") {
        var okAt = shortTime(source.last_success_at);
        time.textContent = okAt ? "最后成功 " + okAt : "尚未成功取数";
      } else {
        time.textContent = SOURCE_STATUS_TEXT[status] || "";
      }

      item.appendChild(dot);
      item.appendChild(name);
      item.appendChild(time);
      list.appendChild(item);
    });
  }

  /**
   * 日志落点与日志健康。
   *
   * 日志写不进去时服务照常跑（降级为只写标准输出），但现场必须知道——
   * 否则页面一切正常、日志一个字都没落，出事时连日志都没得翻。
   */
  function renderLogHealth(metrics) {
    var node = document.querySelector("[data-role='summary-log']");
    var label = document.querySelector("[data-role='summary-log-text']");
    if (!node || !label) {
      return;
    }
    if (metrics.log_degraded) {
      label.textContent =
        "运行日志写入异常（累计失败 " + (metrics.log_write_errors || 0) +
        " 次），已降级为仅标准输出，请检查日志目录权限与磁盘空间";
      node.classList.add("is-degraded");
      return;
    }
    node.classList.remove("is-degraded");
    label.textContent = metrics.log_path
      ? "运行日志：" + metrics.log_path
      : "运行日志：未启用（仅标准输出）";
  }

  /**
   * 拉一次运行摘要。
   *
   * 静态骨架服务（csqc.web.serve）没有 /api/summary：第一次拉不到就
   * 不再拉，页面保持骨架样，不刷控制台报错。
   */
  function refreshSummary() {
    return fetch("/api/summary", { headers: { Accept: "application/json" } })
      .then(function (response) {
        if (!response.ok) {
          throw new Error("摘要接口返回 " + response.status);
        }
        return response.json();
      })
      .then(function (payload) {
        renderSummary(payload);
        return payload;
      });
  }

  /** 摘要条轮询：先拉一次，成功后才开始定时拉。 */
  function startSummaryPolling() {
    refreshSummary().then(
      function () {
        window.setInterval(function () {
          refreshSummary().catch(function () {
            /* 摘要拉不到时保留上一次的内容，不清空、不报错 */
          });
        }, SUMMARY_INTERVAL);
      },
      function () {
        /* 静态骨架模式：没有摘要接口，保持骨架样 */
      }
    );
  }

  /* ============================================================
   * 断点墙：核查类产品的主界面
   *
   * 主界面是表格。一屏要看完几十条断点，表格得撑得住：
   *
   * * 粘性表头 + 行悬停 + 数值列 tabular-nums 右对齐（长表滚动时不跳字）；
   * * 四类筛选（科室 / 条款 / 状态 / 时间范围）+ 缺环倒挂优先的排序，
   *   都在服务端做，翻页不会丢筛选；
   * * 超过一页就分页，页码与筛选联动：改了筛选回到第 1 页；
   * * 逐条勾选与整页勾选分开计数，跨页勾选保留；
   * * 批量确认逐条回执，失败项单独标出来，不吞掉。
   * ============================================================ */

  /* ============================================================
   * 证据抽屉与人工确认
   *
   * 人工确认是本产品**唯一的状态推进入口**——服务不替人开单。因此抽屉
   * 这一段必须把「凭什么这么判」摆全，质控员才敢按确认：
   *
   * * 条款号 + 条款文本快照（判定当时那一版原文，带文号）；
   * * 采信文书列表（文书号 + 原文行号可点回）；
   * * 未采信的文书单列一栏，带剔除原因——不让它悄悄消失；
   * * 确认走二次确认（改业务状态的动作不能一点就生效）；
   * * 驳回强制填理由，空理由前端拦一道、后端再拦一道；
   * * 确认后回填状态，开单后回填回执号；重复开单命中幂等，不出第二张单；
   * * 越权（403）给可读提示，不静默失败。
   * ============================================================ */

  var BREAKS_URL = "/api/breaks";
  var FACETS_URL = "/api/breaks/facets";
  var CONFIRM_BATCH_URL = "/api/breaks/confirm-batch";
  var VISITS_URL = "/api/visits";

  /** 断点墙单页上限：超过 200 行就分页。 */
  var MAX_PAGE_SIZE = 200;
  var PAGE_SIZES = [50, 100, 200];

  /** 断点状态 → 标签样式（与页面上的语义色一一对应）。 */
  var STATE_TAGS = {
    detected: "tag--warning",
    confirmed: "tag--info",
    issued: "tag--info",
    rectifying: "tag--info",
    closed: "tag--success",
    rejected: "tag--undecided"
  };

  /**
   * 判定结论 → 展示形态。
   *
   * 结论名取自判定内核的词汇表（缺环 / 倒挂 / 超期 / 缺签 / 频次不足 /
   * 连带缺环 / 拒判 / 补记 / 判不了 / 合规）。未知结论按「待人工判定」
   * 的中性灰处理——宁可标灰，也不要给它安一个不该有的颜色。
   */
  var VERDICT_META = {
    "缺环": { cls: "verdict--danger", icon: "i-alert", label: "缺环" },
    "倒挂": { cls: "verdict--danger", icon: "i-arrow-down-left", label: "时序倒挂" },
    "超期": { cls: "verdict--danger", icon: "i-clock", label: "超期" },
    "缺签": { cls: "verdict--danger", icon: "i-alert", label: "缺签" },
    "频次不足": { cls: "verdict--danger", icon: "i-alert", label: "查房频次不足" },
    "连带缺环": { cls: "verdict--undecided", icon: "i-help", label: "连带缺环" },
    "拒判": { cls: "verdict--undecided", icon: "i-help", label: "待人工判定" },
    "补记": { cls: "verdict--undecided", icon: "i-help", label: "补记" },
    "判不了": { cls: "verdict--undecided", icon: "i-help", label: "判不了" },
    "合规": { cls: "verdict--success", icon: "i-shield-check", label: "合规" }
  };

  /** 断点墙的全部状态。 */
  var wall = {
    visitNo: "",
    keyword: "",
    dept: "",
    ruleCode: "",
    state: "",
    timeFrom: "",
    timeTo: "",
    batchNo: "",
    sort: "priority",
    page: 1,
    pageSize: MAX_PAGE_SIZE,
    pages: 1,
    total: 0,
    items: [],
    selection: {},
    failures: {}
  };

  /** 骨架演示模式（URL 带 ?state=）：不接真实数据，三栏摆示例。 */
  var demoMode = false;

  /** 静态模式（URL 带 ?live=off）：数据只取一次，不连实时通道。 */
  var liveMode = true;

  /** 断点定位键：与库表主键一致（住院号 + 条款号 + 制度节点 + 文书号）。 */
  function keyOf(item) {
    return [item.visit_no, item.rule_code, item.node_kind || "", item.doc_id || ""].join("|");
  }

  /** HTML 转义：文书号、科室名都来自院内导出文件，不能直接拼进 DOM。 */
  function esc(value) {
    return String(value === undefined || value === null ? "" : value)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  /** 「2026-11-28 09:30:00」→「2026-11-28 09:30」。 */
  function shortStamp(stamp) {
    var value = String(stamp || "");
    return value.length >= 16 ? value.slice(0, 16) : value;
  }

  function wallRoot() {
    return document.getElementById("wall");
  }

  /**
   * 每栏各有自己的三态。
   *
   * 断点墙取数失败时，住院列表不该跟着一起进错态——左栏还能用，质控员
   * 至少能看见这次核查了哪几个住院。所以三栏各自带一个
   * ``data-region-state``，谁的数据出问题谁进错态。
   *
   * @param {string} selector 面板选择器。
   * @param {string} name loading / ready / empty / error。
   */
  function setRegionState(selector, name) {
    var panel = document.querySelector(selector);
    if (panel) {
      panel.dataset.regionState = name;
      /* 加载中就把这一块标成 busy，读屏软件知道它在忙，不会当成空页 */
      panel.setAttribute("aria-busy", name === "loading" ? "true" : "false");
    }
  }

  /**
   * 加载态的进度提示。
   *
   * 骨架屏只说明「在忙」，不说明「忙到哪儿了」——质控员等着的时候，
   * 一行「第 12 / 60 份」比一块闪着的骨架有用得多。没数可说的时候就写
   * 「正在取…」这种不撒谎的短句。
   *
   * @param {string} role 提示节点的 data-role。
   * @param {string} value 提示文字。
   */
  function loadingHint(role, value) {
    var node = document.querySelector("[data-role='" + role + "']");
    if (node) {
      node.textContent = value;
    }
  }

  /**
   * 当前生效的筛选条件（给质控员看的一行字）。
   *
   * 筛选叠多了以后，「为什么这条没出来」全靠记。这里把生效的筛选摆出来，
   * 一眼能看出自己筛了什么。
   */
  function renderActiveFilters() {
    var box = document.querySelector("[data-role='filters-active']");
    if (!box) {
      return;
    }
    var chips = [];
    if (wall.visitNo) {
      chips.push("住院号 " + wall.visitNo);
    }
    if (wall.keyword) {
      chips.push("关键词 " + wall.keyword);
    }
    if (wall.dept) {
      chips.push("科室 " + wall.dept);
    }
    if (wall.ruleCode) {
      chips.push("条款 " + wall.ruleCode);
    }
    if (wall.state) {
      chips.push("状态 " + wall.state);
    }
    if (wall.timeFrom) {
      chips.push("时间起 " + wall.timeFrom);
    }
    if (wall.timeTo) {
      chips.push("时间止 " + wall.timeTo);
    }
    box.textContent = "";
    if (!chips.length) {
      box.hidden = true;
      return;
    }
    var label = document.createElement("span");
    label.className = "filters-active__label";
    label.textContent = "当前筛选";
    box.appendChild(label);
    chips.forEach(function (chip) {
      var node = document.createElement("span");
      node.className = "filters-active__chip";
      node.textContent = chip;
      box.appendChild(node);
    });
    var clear = document.createElement("button");
    clear.className = "btn btn--ghost btn--sm";
    clear.type = "button";
    clear.dataset.role = "wall-clear-filters";
    clear.textContent = "清除筛选";
    box.appendChild(clear);
    box.hidden = false;
  }

  /**
   * 操作反馈（toast）。
   *
   * 四种语气分开摆：成功 / 失败 / 待重发（警告）/ 幂等命中（提示）。
   * 失败一律不吞——写动作出了岔子，质控员必须看得见。
   *
   * @param {string} message 提示文字。
   * @param {string} [kind] ok / error / warn / info。
   */
  function toast(message, kind) {
    var stack = document.querySelector("[data-role='toast-stack']");
    if (!stack) {
      return;
    }
    var tone = ["ok", "error", "warn", "info"].indexOf(kind) === -1 ? "ok" : kind;
    var item = document.createElement("div");
    item.className = "toast toast--" + tone;
    item.setAttribute("role", tone === "error" ? "alert" : "status");
    item.textContent = message;
    stack.appendChild(item);
    window.setTimeout(function () {
      if (item.parentNode) {
        item.parentNode.removeChild(item);
      }
    }, 6000);
  }

  /**
   * 二次确认：批量确认 / 驳回 / 开单都会改业务状态，动手前先问一句。
   *
   * @param {string} message 弹层里的话（说清会改什么状态）。
   * @param {Function} onOk 点「确认」之后做的事。
   * @param {Object} [options] title 标题 / danger 危险动作（按钮换成警示色）/
   *     reason 需要填理由（理由为空时「确认」点不动）/ okLabel 确认按钮文案。
   */
  function askConfirm(message, onOk, options) {
    var opts = options || {};
    var modal = document.querySelector("[data-role='modal']");
    var desc = document.querySelector("[data-role='modal-desc']");
    var ok = document.querySelector("[data-role='modal-ok']");
    var cancel = document.querySelector("[data-role='modal-cancel']");
    var title = document.querySelector("[data-role='modal-title']");
    var reasonBox = document.querySelector("[data-role='modal-reason']");
    var reasonInput = document.querySelector("[data-role='modal-reason-input']");
    var reasonError = document.querySelector("[data-role='modal-reason-error']");
    if (!modal || !desc || !ok || !cancel) {
      onOk();
      return;
    }
    var previousFocus = document.activeElement;
    desc.textContent = message;
    if (title) {
      title.textContent = opts.title || "确认操作";
    }
    ok.textContent = opts.okLabel || "确认";
    ok.classList.toggle("btn--danger", Boolean(opts.danger));
    ok.classList.toggle("btn--primary", !opts.danger);
    if (reasonBox && reasonInput) {
      reasonBox.hidden = !opts.reason;
      reasonInput.value = "";
      if (reasonError) {
        reasonError.hidden = true;
      }
      reasonInput.classList.remove("is-invalid");
      if (opts.reason) {
        ok.disabled = true;
      } else {
        ok.disabled = false;
      }
    }
    modal.hidden = false;

    function close() {
      modal.hidden = true;
      ok.removeEventListener("click", accept);
      cancel.removeEventListener("click", close);
      document.removeEventListener("keydown", onKeydown);
      ok.classList.remove("btn--danger");
      ok.classList.add("btn--primary");
      ok.disabled = false;
      if (previousFocus && previousFocus.focus) {
        previousFocus.focus();
      }
    }
    function accept() {
      if (opts.reason && reasonInput && !reasonInput.value.trim()) {
        if (reasonError) {
          reasonError.hidden = false;
        }
        reasonInput.classList.add("is-invalid");
        reasonInput.focus();
        return;
      }
      var reason = reasonInput ? reasonInput.value.trim() : "";
      close();
      onOk(reason);
    }
    /** Esc 也能退掉二次确认——键盘用户不该被逼着去点「取消」。 */
    function onKeydown(event) {
      if (event.key === "Escape") {
        close();
        return;
      }
      /* 焦点圈在弹层里：Tab 不许跑到弹层外面去 */
      if (event.key !== "Tab") {
        return;
      }
      var focusables = Array.prototype.filter.call(
        modal.querySelectorAll(
          "button:not([disabled]), textarea:not([disabled]), input:not([disabled]), [href]"
        ),
        /* 藏在 [hidden] 容器里的控件不算（理由框没打开时不在 Tab 序列里） */
        function (node) {
          return !node.closest("[hidden]");
        }
      );
      if (!focusables.length) {
        return;
      }
      var first = focusables[0];
      var last = focusables[focusables.length - 1];
      if (event.shiftKey && document.activeElement === first) {
        event.preventDefault();
        last.focus();
      } else if (!event.shiftKey && document.activeElement === last) {
        event.preventDefault();
        first.focus();
      }
    }
    if (opts.reason && reasonInput) {
      reasonInput.addEventListener("input", function () {
        ok.disabled = !reasonInput.value.trim();
        if (reasonInput.value.trim()) {
          if (reasonError) {
            reasonError.hidden = true;
          }
          reasonInput.classList.remove("is-invalid");
        }
      });
      reasonInput.focus();
    } else {
      ok.focus();
    }
    ok.addEventListener("click", accept);
    cancel.addEventListener("click", close);
    document.addEventListener("keydown", onKeydown);
  }

  /* ---------- 渲染 ---------- */

  function verdictCell(verdict) {
    var meta = VERDICT_META[verdict] || {
      cls: "verdict--undecided",
      icon: "i-help",
      label: verdict || "待人工判定"
    };
    return (
      '<span class="verdict ' + meta.cls + '">' +
      '<svg class="icon" aria-hidden="true"><use href="#' + meta.icon + '"/></svg>' +
      esc(meta.label) +
      "</span>"
    );
  }

  function stateCell(state, label, failure) {
    if (failure) {
      return (
        '<span class="tag tag--danger" title="' + esc(failure) + '">确认失败</span>'
      );
    }
    var cls = STATE_TAGS[state] || "tag--plain";
    return '<span class="tag ' + cls + '">' + esc(label || state || "") + "</span>";
  }

  /** 渲染断点墙表格（整表重绘：核查表一页最多 200 行，重绘比增量省心）。 */
  function renderRows(items) {
    var body = document.getElementById("wall-rows");
    if (!body) {
      return;
    }
    body.textContent = "";
    items.forEach(function (item) {
      var key = keyOf(item);
      var row = document.createElement("tr");
      row.className = "row";
      row.dataset.key = key;
      if (item.verdict === "拒判" || item.verdict === "判不了" || item.verdict === "补记") {
        row.classList.add("row--undecided");
      }
      if (wall.failures[key]) {
        row.classList.add("row--failed");
      }
      if (wall.selection[key]) {
        row.classList.add("is-selected");
      }

      var checked = wall.selection[key] ? " checked" : "";
      var label = "选择断点 " + item.visit_no + " / " + (item.doc_id || item.rule_code);

      var clause = item.rule_clause || item.rule_code || "";
      var nodeLabel = item.node_label || item.node_kind || "";
      /* 乐观更新期间，状态列先按界面上的新状态摆；请求失败会回滚，
       * 成功后由服务端数据接管（见 applyOptimistic / rollbackOptimistic）。 */
      var patch = optimistic ? optimistic.peek(key) : null;
      var shownState = patch ? patch.state : item.state;
      var shownLabel = patch ? patch.state_label : item.state_label;
      var cells = [
        '<td class="col-check"><label class="check">' +
          '<input class="check__input" type="checkbox" data-key="' + esc(key) + '"' + checked + ">" +
          '<span class="check__label sr-only">' + esc(label) + "</span>" +
          "</label></td>",
        '<td class="num">' + esc(item.visit_no) + "</td>",
        "<td>" + esc(item.dept_code || "") + "</td>",
        '<td title="' + esc(nodeLabel) + '">' + esc(nodeLabel) + "</td>",
        '<td><span class="clause" title="' + esc(clause) + '">' + esc(clause) + "</span></td>",
        "<td>" + verdictCell(item.verdict) + "</td>",
        '<td><span class="doc-no">' + esc(item.doc_id || "—") + "</span></td>",
        '<td class="num">' + esc(shortStamp(item.doc_time)) + "</td>",
        "<td>" + stateCell(shownState, shownLabel, wall.failures[key]) + "</td>"
      ];
      cells.forEach(function (html) {
        var cell = document.createElement("td");
        cell.innerHTML = html;
        row.appendChild(cell);
      });
      body.appendChild(row);
    });
  }

  /** 分页控件：页码与筛选联动（改筛选回第 1 页，翻页保留筛选）。 */
  function renderPager() {
    text("pager-total", wall.total);
    text("pager-page", wall.page);
    text("pager-pages", wall.pages);
    text("pager-size", wall.pageSize);
    text("wall-count", wall.total);

    var prev = document.querySelector("[data-role='pager-prev']");
    var next = document.querySelector("[data-role='pager-next']");
    if (prev) {
      prev.disabled = wall.page <= 1;
    }
    if (next) {
      next.disabled = wall.page >= wall.pages;
    }
  }

  /** 批量确认按钮的文案与禁用态：没选中就禁用，跨页勾选也算数。 */
  function refreshBulkState() {
    var count = Object.keys(wall.selection).length;
    var bulkButton = document.querySelector("[data-role='bulk-confirm']");
    if (bulkButton) {
      bulkButton.disabled = count === 0;
      bulkButton.textContent =
        count === 0 ? "批量确认（未选中）" : "批量确认（" + count + " 条）";
    }
    /* 批量操作条：勾上东西才出现，免得空占一行地方 */
    var bar = document.querySelector("[data-role='bulk-bar']");
    if (bar) {
      bar.hidden = count === 0;
      text("bulk-selected-count", count);
    }
    ["bulk-issue", "bulk-reject"].forEach(function (role) {
      var button = document.querySelector("[data-role='" + role + "']");
      if (button) {
        button.disabled = count === 0;
      }
    });
  }

  /** 批量确认回执：成功与失败分开列，失败的给出原因。 */
  function renderBulkResult(payload) {
    var box = document.querySelector("[data-role='bulk-result']");
    var list = document.querySelector("[data-role='bulk-result-list']");
    var head = document.querySelector("[data-role='bulk-result-text']");
    if (!box || !list || !head) {
      return;
    }
    list.textContent = "";
    var failed = (payload.items || []).filter(function (item) {
      return !item.ok;
    });
    head.textContent =
      "批量确认完成：已确认 " + payload.succeeded + " 条，失败 " + payload.failed + " 条";
    failed.forEach(function (item) {
      var li = document.createElement("li");
      li.className = "bulk-result__item bulk-result__item--failed";
      li.textContent =
        item.visit_no + " / " + item.rule_code + "：" + (item.message || "确认失败");
      list.appendChild(li);
    });
    box.hidden = false;
  }

  /* ---------- 取数与筛选 ---------- */

  function currentQuery() {
    var params = new URLSearchParams();
    if (wall.visitNo) {
      params.set("visit_no", wall.visitNo);
    }
    if (wall.keyword) {
      params.set("keyword", wall.keyword);
    }
    if (wall.dept) {
      params.set("dept", wall.dept);
    }
    if (wall.ruleCode) {
      params.set("rule_code", wall.ruleCode);
    }
    if (wall.state) {
      params.set("state", wall.state);
    }
    if (wall.timeFrom) {
      params.set("time_from", wall.timeFrom);
    }
    if (wall.timeTo) {
      params.set("time_to", wall.timeTo);
    }
    if (wall.batchNo) {
      params.set("batch_no", wall.batchNo);
    }
    params.set("sort", wall.sort);
    params.set("limit", String(wall.pageSize));
    params.set("offset", String((wall.page - 1) * wall.pageSize));
    return params.toString();
  }

  /**
   * 视图切换动效（第三处动效：320ms）。
   *
   * 只在真的换了一屏内容时才用（重取断点墙、换批次）；浏览器不支持
   * View Transitions 时直接执行，功能不受影响。
   *
   * **数据不能等动效**：``startViewTransition`` 的更新回调要等到下一个
   * 渲染时机才跑，页面在后台标签、headless 抓图、无合成器的环境里可能
   * 一直不来——那样断点墙就会一直停在旧数据上（看着像没刷新）。所以
   * 这里加一道兜底：过渡没跑起来时，最多 150 毫秒后直接把数据画上去，
   * 动效只是锦上添花，数据必须落地。
   *
   * @param {Function} update 要重绘的那一步。
   */
  function withViewTransition(update) {
    var painted = false;
    function paint() {
      if (painted) {
        return;
      }
      painted = true;
      update();
    }
    if (!document.startViewTransition) {
      paint();
      return;
    }
    var transition = null;
    try {
      transition = document.startViewTransition(paint);
    } catch (error) {
      paint();
      return;
    }
    /* 过渡被跳过（finished 仍会兑现）或被打断时，补一次；浏览器整个
     * 不回调时，靠下面的兜底计时器。 */
    if (transition && transition.finished && transition.finished.then) {
      transition.finished.then(paint, paint);
    }
    window.setTimeout(paint, 150);
  }

  /** 当前是否挂着筛选条件（决定空态说「没断点」还是「没结果」）。 */
  function hasActiveFilters() {
    return Boolean(
      wall.visitNo ||
        wall.keyword ||
        wall.dept ||
        wall.ruleCode ||
        wall.state ||
        wall.timeFrom ||
        wall.timeTo
    );
  }

  /** 拉一次断点清单。失败与空是两种状态，页面分开显示。 */
  function loadWall() {
    setRegionState(".panel--wall", "loading");
    loadingHint(
      "wall-loading-hint",
      wall.total
        ? "正在核查本批断点（上批 " + wall.total + " 条）……"
        : "正在核查本批断点……"
    );
    return fetch(BREAKS_URL + "?" + currentQuery(), {
      headers: { Accept: "application/json" }
    })
      .then(function (response) {
        if (!response.ok) {
          throw new Error("断点清单接口返回 " + response.status);
        }
        return response.json();
      })
      .then(function (payload) {
        wall.total = payload.total || 0;
        wall.pages = payload.pages || 1;
        wall.page = payload.page || 1;
        wall.items = payload.items || [];
        if (!wall.items.length) {
          setRegionState(".panel--wall", "empty");
          renderEmptyWall();
          renderRows([]);
          renderPager();
          return;
        }
        setRegionState(".panel--wall", "ready");
        /* 换了一屏内容才有过渡动效（第三处动效：320ms） */
        withViewTransition(function () {
          renderRows(wall.items);
          renderPager();
        });
      })
      .catch(function (error) {
        setRegionState(".panel--wall", "error");
        var desc = document.querySelector("[data-role='wall-error-desc']");
        if (desc) {
          desc.textContent =
            "断点清单取不到：" + error.message + "。请让信息科核对服务进程与取数视图。";
        }
      });
  }

  /**
   * 空态的两句话：「这批没查出断点」与「当前筛选下没结果」不是一回事，
   * 混成一句会让质控员以为系统没干活。
   */
  function renderEmptyWall() {
    var title = document.querySelector("[data-role='wall-empty-title']");
    var desc = document.querySelector("[data-role='wall-empty-desc']");
    var clear = document.querySelector("[data-role='wall-empty-clear']");
    var filtered = hasActiveFilters();
    if (title) {
      title.textContent = filtered ? "当前筛选下没有断点" : "本批没有发现断点";
    }
    if (desc) {
      desc.textContent = filtered
        ? "筛选条件太窄或太严了，清掉筛选再看一遍这批住院的全部断点。"
        : "这批住院的制度链都走完了，没查出断点。可以看下一批，或等新批次投递进来。";
    }
    if (clear) {
      clear.hidden = !filtered;
    }
  }

  /** 筛选条件变了：回到第 1 页重新拉（页码与筛选必须联动）。 */
  function reloadFromFirstPage() {
    wall.page = 1;
    renderActiveFilters();
    return loadWall();
  }

  /** 筛选可选项：科室 / 条款（取全量，不受当前筛选影响）。 */
  function loadFacets() {
    return fetch(FACETS_URL, { headers: { Accept: "application/json" } })
      .then(function (response) {
        if (!response.ok) {
          throw new Error("筛选项接口返回 " + response.status);
        }
        return response.json();
      })
      .then(function (facets) {
        fillSelect(
          document.getElementById("dept"),
          (facets.depts || []).map(function (dept) {
            return { value: dept, label: dept };
          })
        );
        fillSelect(
          document.getElementById("rule"),
          (facets.rules || []).map(function (rule) {
            return {
              value: rule.rule_code,
              label: rule.rule_code + " " + (rule.rule_clause || "") + "（" + rule.hits + " 条）"
            };
          })
        );
      })
      .catch(function () {
        /* 筛选项拉不到时下拉框留空，不影响主流程 */
      });
  }

  function fillSelect(select, options) {
    if (!select) {
      return;
    }
    var first = select.options[0];
    var keepValue = select.value;
    select.textContent = "";
    if (first) {
      select.appendChild(first);
    }
    options.forEach(function (option) {
      var node = document.createElement("option");
      node.value = option.value;
      node.textContent = option.label;
      select.appendChild(node);
    });
    if (keepValue) {
      select.value = keepValue;
    }
  }

  /* ---------- 住院列表：真实数据 + 点一下按住院筛断点 ---------- */

  function loadVisits() {
    setRegionState(".panel--visits", "loading");
    loadingHint("visits-loading-hint", "正在取住院清单，本批 — 份");
    /* 住院清单跟着批次走：页头选哪一批，左栏就摆哪一批的住院。 */
    var query = wall.batchNo ? "?batch_no=" + encodeURIComponent(wall.batchNo) : "";
    return fetch(VISITS_URL + query, { headers: { Accept: "application/json" } })
      .then(function (response) {
        if (!response.ok) {
          throw new Error("住院清单接口返回 " + response.status);
        }
        return response.json();
      })
      .then(function (payload) {
        renderVisits(payload.items || []);
        setRegionState(".panel--visits", payload.items && payload.items.length ? "ready" : "empty");
      })
      .catch(function (error) {
        /* 住院清单拉不到时左栏进错态，断点墙照常用 */
        setRegionState(".panel--visits", "error");
        var desc = document.querySelector("[data-role='visits-error-desc']");
        if (desc) {
          desc.textContent =
            "住院清单取不到：" + error.message + "。请让信息科核对服务进程是否还在跑。";
        }
      });
  }

  function renderVisits(visits) {
    var list = document.querySelector(".panel--visits .visit-list");
    if (!list || !visits.length) {
      return;
    }
    list.textContent = "";
    visits.forEach(function (visit) {
      var li = document.createElement("li");
      li.className = "visit-item";
      li.dataset.visitNo = visit.visit_no;

      var no = document.createElement("span");
      no.className = "visit-item__no num";
      no.textContent = visit.visit_no;

      var dept = document.createElement("span");
      dept.className = "visit-item__dept";
      dept.textContent = visit.dept_code || "";

      var badge = document.createElement("span");
      var pending = Number(visit.pending_count || 0);
      var total = Number(visit.breakpoint_count || 0);
      badge.className =
        "visit-item__badge " + (pending > 0 ? "badge--danger" : "badge--undecided") + " num";
      badge.textContent = String(total);

      li.appendChild(no);
      li.appendChild(dept);
      li.appendChild(badge);
      list.appendChild(li);
    });
  }

  /* ---------- 交互接线 ---------- */

  function wireWall() {
    var body = document.getElementById("wall-rows");
    var checkAll = document.getElementById("check-all");

    if (body) {
      // 事件委托：整表重绘后不必重新绑事件。
      body.addEventListener("change", function (event) {
        var input = event.target;
        if (!input.classList || !input.classList.contains("check__input")) {
          return;
        }
        var key = input.dataset.key;
        if (!key) {
          return;
        }
        if (input.checked) {
          wall.selection[key] = true;
          delete wall.failures[key];
        } else {
          delete wall.selection[key];
        }
        var row = input.closest("tr");
        if (row) {
          row.classList.toggle("is-selected", input.checked);
        }
        refreshBulkState();
      });

      body.addEventListener("click", function (event) {
        if (event.target.closest(".check")) {
          return;
        }
        var row = event.target.closest("tr.row");
        if (!row) {
          return;
        }
        Array.prototype.forEach.call(body.querySelectorAll("tr.row"), function (other) {
          other.classList.remove("is-selected");
        });
        row.classList.add("is-selected");
        showBreakpoint(row.dataset.key);
        openDrawer();
      });
    }

    if (checkAll) {
      checkAll.addEventListener("change", function () {
        wall.items.forEach(function (item) {
          var key = keyOf(item);
          if (checkAll.checked) {
            wall.selection[key] = true;
          } else {
            delete wall.selection[key];
          }
        });
        renderRows(wall.items);
        refreshBulkState();
      });
    }

    var drawerClose = document.querySelector("[data-role='drawer-close']");
    if (drawerClose) {
      drawerClose.addEventListener("click", closeDrawer);
    }
  }

  function wireFilters() {
    var kw = document.getElementById("kw");
    if (kw) {
      kw.addEventListener("input", function () {
        wall.keyword = kw.value.trim();
        reloadFromFirstPage();
      });
    }
    ["dept", "rule", "state-filter", "wall-sort"].forEach(function (id) {
      var node = document.getElementById(id);
      if (!node) {
        return;
      }
      node.addEventListener("change", function () {
        if (id === "dept") {
          wall.dept = node.value;
        } else if (id === "rule") {
          wall.ruleCode = node.value;
        } else if (id === "state-filter") {
          wall.state = node.value;
        } else if (id === "wall-sort") {
          wall.sort = node.value;
        }
        reloadFromFirstPage();
      });
    });

    [["time-from", "timeFrom"], ["time-to", "timeTo"]].forEach(function (pair) {
      var node = document.getElementById(pair[0]);
      if (!node) {
        return;
      }
      node.addEventListener("change", function () {
        wall[pair[1]] = node.value;
        reloadFromFirstPage();
      });
    });

    var reset = document.querySelector("[data-role='wall-reset']");
    if (reset) {
      reset.addEventListener("click", resetFilters);
    }

    var active = document.querySelector("[data-role='filters-active']");
    if (active) {
      active.addEventListener("click", function (event) {
        var button = event.target.closest("[data-role='wall-clear-filters']");
        if (button) {
          resetFilters();
        }
      });
    }

    var pageSize = document.getElementById("page-size");
    if (pageSize) {
      pageSize.addEventListener("change", function () {
        var size = Number(pageSize.value);
        wall.pageSize = PAGE_SIZES.indexOf(size) === -1 ? MAX_PAGE_SIZE : size;
        reloadFromFirstPage();
      });
    }

    var prev = document.querySelector("[data-role='pager-prev']");
    if (prev) {
      prev.addEventListener("click", function () {
        if (wall.page > 1) {
          wall.page -= 1;
          loadWall();
        }
      });
    }
    var next = document.querySelector("[data-role='pager-next']");
    if (next) {
      next.addEventListener("click", function () {
        if (wall.page < wall.pages) {
          wall.page += 1;
          loadWall();
        }
      });
    }
  }

  /** 清空全部筛选条件，回到「本批全部断点」。 */
  function resetFilters() {
    wall.visitNo = "";
    announceVisit("");
    wall.keyword = "";
    wall.dept = "";
    wall.ruleCode = "";
    wall.state = "";
    wall.timeFrom = "";
    wall.timeTo = "";
    wall.sort = "priority";
    wall.page = 1;
    ["kw", "dept", "rule", "state-filter", "time-from", "time-to"].forEach(function (id) {
      var node = document.getElementById(id);
      if (node) {
        node.value = "";
      }
    });
    var sort = document.getElementById("wall-sort");
    if (sort) {
      sort.value = "priority";
    }
    var selected = document.querySelector(".panel--visits .visit-item.is-selected");
    if (selected) {
      selected.classList.remove("is-selected");
    }
    return reloadFromFirstPage();
  }

  /**
   * 批量驳回：理由必填（一条理由适用于这批勾选项），走**服务端**同一套
   * 驳回逻辑——前端不自己改状态，理由也进审计。
   */
  function wireBulkReject() {
    var button = document.querySelector("[data-role='bulk-reject']");
    if (!button) {
      return;
    }
    button.addEventListener("click", function () {
      var keys = Object.keys(wall.selection);
      if (!keys.length) {
        return;
      }
      askConfirm(
        "将把选中的 " + keys.length + " 条断点逐条驳回，驳回后不再进整改单，理由会留进审计记录。",
        function (reason) {
          submitBulkAction(keys, "/api/breaks/reject", reason, "批量驳回");
        },
        {
          title: "批量驳回",
          danger: true,
          reason: true,
          okLabel: "驳回这 " + keys.length + " 条"
        }
      );
    });
  }

  /**
   * 批量开整改单：外发是不可撤回的动作，弹层里先把话说清楚。
   *
   * 逐条外发、逐条回执：开成的拿回执号，没开成的（未确认 / 对端忙）单独
   * 标出来，不吞掉。没确认过的断点服务端会挡回来（409），页面上直接写
   * 「未确认」——这正是「服务不自动开单」这条纪律的落点。
   */
  function wireBulkIssue() {
    var button = document.querySelector("[data-role='bulk-issue']");
    if (!button) {
      return;
    }
    button.addEventListener("click", function () {
      var keys = Object.keys(wall.selection);
      if (!keys.length) {
        return;
      }
      askConfirm(
        "将把选中的 " + keys.length +
          " 条断点逐条开成医务科整改单。开出去不能撤回，只能追加关闭；没确认过的会开不出来。",
        function () {
          submitBulkAction(keys, "/api/breaks/issue", "", "批量开整改单");
        },
        {
          title: "批量开整改单",
          danger: true,
          okLabel: "开这 " + keys.length + " 张单"
        }
      );
    });
  }

  /** 清除勾选。 */
  function wireBulkClear() {
    var button = document.querySelector("[data-role='bulk-clear']");
    if (!button) {
      return;
    }
    button.addEventListener("click", function () {
      wall.selection = {};
      renderRows(wall.items);
      refreshBulkState();
    });
  }

  /**
   * 批量动作的执行体：逐条 POST，逐条回执。
   *
   * 服务端的批量确认接口只覆盖「确认」这一件事；开单与驳回仍走单条接口，
   * 一条一条发——外发是**改业务状态**的动作，一条失败不该把整批拖下水。
   *
   * @param {string[]} keys 断点定位键。
   * @param {string} url 单条接口路径。
   * @param {string} reason 驳回理由（开单时为空）。
   * @param {string} label 提示文案里的动作名。
   */
  function submitBulkAction(keys, url, reason, label) {
    var items = keys.map(function (key) {
      var parts = key.split("|");
      return {
        visit_no: parts[0] || "",
        rule_code: parts[1] || "",
        node_kind: parts[2] || "",
        doc_id: parts[3] || ""
      };
    });
    var bar = document.querySelector("[data-role='bulk-bar']");
    if (bar) {
      Array.prototype.forEach.call(
        bar.querySelectorAll("button"),
        function (button) {
          button.disabled = true;
        }
      );
    }
    var succeeded = 0;
    var failed = 0;
    var pending = 0;
    var duplicate = 0;
    var lines = [];
    var chain = items.reduce(function (promise, item) {
      return promise.then(function () {
        return fetch(url, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            visit_no: item.visit_no,
            rule_code: item.rule_code,
            node_kind: item.node_kind,
            doc_id: item.doc_id,
            reason: reason || ""
          })
        })
          .then(function (response) {
            return response.json().then(function (payload) {
              return { ok: response.ok, status: response.status, payload: payload || {} };
            });
          })
          .then(function (result) {
            var payload = result.payload;
            var labelText = item.visit_no + " / " + item.rule_code;
            if (!result.ok) {
              failed += 1;
              lines.push({
                text: labelText + "：" + actionError(payload, "动作失败（HTTP " + result.status + "）"),
                failed: true
              });
              return;
            }
            /* 开单接口失败也走 200：body 里的 ok=false 才是真失败 */
            if (payload.ok === false) {
              if (payload.retryable) {
                pending += 1;
                lines.push({
                  text:
                    labelText + "：外发未成功，已进待重发队列（" +
                    (payload.page_hint || payload.summary || "稍后自动重发") + "）",
                  failed: false,
                  pending: true
                });
              } else {
                failed += 1;
                lines.push({
                  text: labelText + "：" + (payload.summary || payload.error || "外发失败"),
                  failed: true
                });
              }
              return;
            }
            succeeded += 1;
            if (payload.idempotent_hit) {
              duplicate += 1;
              lines.push({
                text:
                  labelText + "：这张单已开过（回执号 " +
                  (payload.receipt_no || "见回执台账") + "），没有重复建单",
                failed: false
              });
            } else {
              lines.push({
                text: labelText + "：已完成，回执号 " + (payload.receipt_no || "见回执台账"),
                failed: false
              });
            }
          })
          .catch(function (error) {
            failed += 1;
            lines.push({
              text: item.visit_no + " / " + item.rule_code + "：" + error.message,
              failed: true
            });
          });
      });
    }, Promise.resolve());

    return chain
      .then(function () {
        renderBulkOutcome(label, succeeded, failed, pending, lines);
        if (failed) {
          toast(label + "完成：" + succeeded + " 条成功、" + failed + " 条失败（表上已标出）", "error");
        } else if (pending) {
          toast(label + "完成：" + succeeded + " 条已开单、" + pending + " 条待重发", "warn");
        } else if (duplicate && duplicate === succeeded) {
          /* 幂等命中不算新开单：单独一种语气，别让人以为多开了一张 */
          toast(label + "完成：" + succeeded + " 条都已开过，没有重复建单", "info");
        } else {
          toast(label + "完成：" + succeeded + " 条已处理", "ok");
        }
        refreshAfterAction();
      })
      .catch(function (error) {
        toast(label + "失败：" + error.message, "error");
      })
      .then(function () {
        if (bar) {
          Array.prototype.forEach.call(
            bar.querySelectorAll("button"),
            function (button) {
              button.disabled = false;
            }
          );
        }
        refreshBulkState();
      });
  }

  /** 批量动作的回执条：成功、待重发、失败分开列。 */
  function renderBulkOutcome(label, succeeded, failed, pending, lines) {
    var box = document.querySelector("[data-role='bulk-result']");
    var head = document.querySelector("[data-role='bulk-result-text']");
    var list = document.querySelector("[data-role='bulk-result-list']");
    if (!box || !head || !list) {
      return;
    }
    list.textContent = "";
    head.textContent =
      label + "完成：成功 " + succeeded + " 条" +
      (pending ? "、待重发 " + pending + " 条" : "") +
      (failed ? "、失败 " + failed + " 条" : "");
    lines.forEach(function (line) {
      var li = document.createElement("li");
      li.className = "bulk-result__item";
      if (line.failed) {
        li.classList.add("bulk-result__item--failed");
      } else if (line.pending) {
        li.classList.add("bulk-result__item--pending");
      }
      li.textContent = line.text;
      list.appendChild(li);
    });
    box.hidden = false;
  }

  /**
   * 三态里的「重试」：错态不是死路，按钮按下就重新取一次。
   */
  function wireRetryButtons() {
    var retry = [
      ["[data-role='wall-retry']", function () { return loadWall(); }],
      ["[data-role='visits-retry']", function () { return loadVisits(); }],
      [
        "[data-role='drawer-retry']",
        function () {
          return drawer.key ? showBreakpoint(drawer.key) : null;
        }
      ],
      [
        "[data-role='chain-retry']",
        function () {
          var opener = document.querySelector("[data-role='chain-open']");
          var visitNo =
            (window.csqcChain && window.csqcChain.state.visitNo) ||
            (opener ? opener.dataset.visitNo : "");
          return visitNo ? window.csqcChain.open(visitNo) : null;
        }
      ]
    ];
    retry.forEach(function (entry) {
      var node = document.querySelector(entry[0]);
      if (node) {
        node.addEventListener("click", entry[1]);
      }
    });
    /* 空态的「清除筛选再看一遍」：跟重置按钮同一套逻辑 */
    var clear = document.querySelector("[data-role='wall-empty-clear']");
    if (clear) {
      clear.addEventListener("click", resetFilters);
    }
    var next = document.querySelector("[data-role='wall-empty-next']");
    if (next) {
      next.addEventListener("click", function () {
        toast("批次由投递目录决定：把下一批清单放进 inbox/batch/ 就会自动核查", "info");
      });
    }
  }

  function wireBulkConfirm() {
    var bulk = document.querySelector("[data-role='bulk-confirm']");
    if (!bulk) {
      return;
    }
    bulk.addEventListener("click", function () {
      var keys = Object.keys(wall.selection);
      if (!keys.length) {
        return;
      }
      askConfirm(
        "将对选中的 " + keys.length + " 条断点逐条确认，状态改为「已确认」。确认后仍可开整改单，是否继续？",
        function () {
          submitBulkConfirm(keys);
        }
      );
    });
  }

  /**
   * 批量确认：走服务端的批量确认接口（与逐条确认同一套服务端逻辑），
   * 逐条回执，失败项单独标出来。
   */
  function submitBulkConfirm(keys) {    var items = keys.map(function (key) {
      var parts = key.split("|");
      return {
        visit_no: parts[0] || "",
        rule_code: parts[1] || "",
        node_kind: parts[2] || "",
        doc_id: parts[3] || ""
      };
    });
    var bulk = document.querySelector("[data-role='bulk-confirm']");
    if (bulk) {
      bulk.disabled = true;
    }
    return fetch(CONFIRM_BATCH_URL, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ items: items })
    })
      .then(function (response) {
        return response.json().then(function (payload) {
          return { ok: response.ok, payload: payload };
        });
      })
      .then(function (result) {
        var payload = result.payload || {};
        if (!result.ok && !payload.items) {
          throw new Error(payload.detail || "批量确认接口返回异常");
        }
        // 失败项单独记下来，逐条标在表上，不吞掉。
        wall.failures = {};
        (payload.items || []).forEach(function (item) {
          if (!item.ok) {
            wall.failures[
              [item.visit_no, item.rule_code, item.node_kind || "", item.doc_id || ""].join("|")
            ] = item.message || "确认失败";
          } else {
            delete wall.selection[
              [item.visit_no, item.rule_code, item.node_kind || "", item.doc_id || ""].join("|")
            ];
          }
        });
        renderBulkResult(payload);
        renderRows(wall.items);
        refreshBulkState();
        if (payload.failed > 0) {
          toast(
            "已确认 " + payload.succeeded + " 条，" + payload.failed + " 条失败（表上已标出）",
            "error"
          );
        } else {
          toast("已确认 " + payload.succeeded + " 条断点", "ok");
        }
      })
      .catch(function (error) {
        toast("批量确认失败：" + error.message, "error");
      })
      .then(function () {
        if (bulk) {
          bulk.disabled = Object.keys(wall.selection).length === 0;
        }
      });
  }

  /**
   * 点一行：把这条断点的证据拉进抽屉。
   *
   * 抽屉数据走服务端一条只读接口（``/api/breaks/detail``），不在前端
   * 拼：条款原文快照、采信文书与原文行号、被剔除的边与原因，都得跟库里
   * 落盘的那份一致——前端拼一份就成了另一套说法。
   *
   * @param {string} key 断点定位键。
   * @param {Object} [explicit] 已知的断点行（深链打开时用；断点不在当前
   *     页时也照样能开抽屉）。
   */
  function showBreakpoint(key, explicit) {
    var item = explicit || null;
    if (!item) {
      wall.items.forEach(function (candidate) {
        if (keyOf(candidate) === key) {
          item = candidate;
        }
      });
    }
    if (!item) {
      return;
    }
    drawer.key = key;
    drawer.item = item;
    setRegionState(".panel--drawer", "loading");
    var params = new URLSearchParams({
      visit_no: item.visit_no || "",
      rule_code: item.rule_code || "",
      node_kind: item.node_kind || "",
      doc_id: item.doc_id || ""
    });
    return fetch("/api/breaks/detail?" + params.toString(), {
      headers: { Accept: "application/json" }
    })
      .then(function (response) {
        return response.json().then(function (payload) {
          return { ok: response.ok, payload: payload };
        });
      })
      .then(function (result) {
        if (!result.ok) {
          var detail = result.payload && result.payload.detail;
          var message =
            detail && detail.message
              ? detail.message
              : "证据接口返回异常";
          throw new Error(message);
        }
        renderDrawer(result.payload);
      })
      .catch(function (error) {
        setRegionState(".panel--drawer", "error");
        var desc = document.querySelector("[data-role='drawer-error-desc']");
        if (desc) {
          desc.textContent =
            "这条断点的依据取不到：" + error.message +
            "。请让信息科核对只读视图连接与批次投递目录。";
        }
      });
  }

  /**
   * 深链打开某一条断点。
   *
   * 质控员从整改通知、审计记录或群里转过来的链接，点开就该直接落到那条
   * 断点的抽屉上，不必先在断点墙里翻到它。
   *
   * @param {string} visitNo 住院号。
   * @param {string} ruleCode 条款号。
   * @param {string} nodeKind 制度节点类型（可空）。
   * @param {string} docId 文书号（可空）。
   */
  function openBreakpointDeepLink(visitNo, ruleCode, nodeKind, docId) {
    var item = {
      visit_no: visitNo || "",
      rule_code: ruleCode || "",
      node_kind: nodeKind || "",
      doc_id: docId || ""
    };
    var key = keyOf(item);
    showBreakpoint(key, item);
    openDrawer();
  }

  /** 抽屉当前选中的断点（键 + 列表行）。 */
  var drawer = { key: "", item: null };

  /** 状态 → 徽标类（与断点墙表格共用一份语义色）。 */
  function stateTag(state, label) {
    var cls = STATE_TAGS[state] || "tag--plain";
    return '<span class="tag ' + cls + '">' + esc(label || state || "") + "</span>";
  }

  /** 一行采信文书：文书号 + 制度环节 + 事件时间 + 原文行号（可点回）。 */
  function adoptedRow(item) {
    var line = item.line_no ? "第 " + item.line_no + " 行" : "行号未登记";
    var pointer = item.pointer || item.doc_id || "";
    var node = item.node_label
      ? '<span class="doc-list__node">' + esc(item.node_label) + "</span>"
      : "";
    return (
      '<li class="doc-row">' +
      '<div class="doc-row__main">' +
      '<span class="doc-no">' + esc(item.doc_id) + "</span>" +
      node +
      "</div>" +
      '<div class="doc-row__sub">' +
      '<span class="doc-list__meta">' +
      '<svg class="icon" aria-hidden="true"><use href="#i-clock"/></svg>' +
      '<span class="num">' + esc(shortStamp(item.event_time)) + "</span>" +
      "</span>" +
      '<span class="doc-list__line num">' + esc(line) + "</span>" +
      '<a class="link" href="#wall" data-pointer="' + esc(pointer) + '">' +
      "点回原文行" +
      '<svg class="icon" aria-hidden="true"><use href="#i-external-link"/></svg>' +
      "</a>" +
      "</div>" +
      "</li>"
    );
  }

  /** 一行未采信文书：文书号 + 剔除原因（不静默消失）。 */
  function droppedRow(item) {
    return (
      '<li class="doc-row">' +
      '<div class="doc-row__main">' +
      '<span class="doc-no">' + esc(item.doc_id) + "</span>" +
      '<span class="doc-list__node">' + esc(item.mask_reason || "未采信") + "</span>" +
      "</div>" +
      '<div class="doc-row__sub">' +
      '<span class="doc-list__line">' + esc(item.detail || "") + "</span>" +
      "</div>" +
      "</li>"
    );
  }

  /** 把抽屉载荷渲染成页面。 */
  function renderDrawer(payload) {
    var drawerPanel = document.querySelector(".panel--drawer");
    if (!drawerPanel) {
      return;
    }
    var fields = {
      visit_no: payload.visit_no,
      node_label: payload.node_label || payload.node_kind,
      rule_clause: payload.rule_clause || payload.rule_code,
      clause_version: payload.clause_version || "—"
    };
    Object.keys(fields).forEach(function (name) {
      var node = drawerPanel.querySelector('[data-field="' + name + '"]');
      if (node) {
        node.textContent = fields[name];
      }
    });
    var verdictNode = drawerPanel.querySelector('[data-field="verdict"]');
    if (verdictNode) {
      verdictNode.innerHTML = verdictCell(payload.verdict);
    }
    var stateNode = drawerPanel.querySelector('[data-field="state"]');
    if (stateNode) {
      stateNode.innerHTML = stateTag(payload.state, payload.state_label);
    }

    var quote = drawerPanel.querySelector('[data-role="drawer-quote"]');
    if (quote) {
      quote.textContent = payload.clause_quote || payload.basis_clause || "";
      quote.hidden = !(payload.clause_quote || payload.basis_clause);
    }
    var basis = drawerPanel.querySelector('[data-role="drawer-basis"]');
    if (basis) {
      var basisText = payload.basis_doc_number
        ? "依据：" + (payload.basis_title || "核心制度要点") + "（" + payload.basis_doc_number + "）"
        : "";
      basis.textContent = basisText;
      basis.hidden = !basisText;
    }
    var note = drawerPanel.querySelector('[data-role="drawer-note"]');
    if (note) {
      // 判定说明不重复条款原文：说清这条结论是怎么得出来的（比对字段、
      // 文书时间、判定时间），条款原文那一栏已经摆在上头。
      var parts = [];
      if (payload.verdict) {
        parts.push("结论「" + payload.verdict + "」");
      }
      if (payload.expected_time_field) {
        parts.push("比对字段 " + payload.expected_time_field);
      }
      if (payload.doc_time) {
        parts.push("采信文书时间 " + shortStamp(payload.doc_time));
      }
      if (payload.decided_at) {
        parts.push("判定时间 " + shortStamp(payload.decided_at));
      }
      note.textContent = parts.length
        ? parts.join(" · ")
        : payload.basis_clause || "";
    }

    var adopted = drawerPanel.querySelector('[data-role="drawer-adopted"]');
    if (adopted) {
      adopted.innerHTML = (payload.adopted || [])
        .map(adoptedRow)
        .join("");
      if (!(payload.adopted || []).length) {
        adopted.innerHTML =
          '<li class="doc-list__empty">这一条没有采信到文书（缺环类断点的常见情形）</li>';
      }
    }
    var dropped = drawerPanel.querySelector('[data-role="drawer-dropped"]');
    if (dropped) {
      dropped.innerHTML = (payload.dropped || []).map(droppedRow).join("");
      if (!(payload.dropped || []).length) {
        dropped.innerHTML = '<li class="doc-list__empty">没有被剔除的文书</li>';
      }
    }
    var droppedCount = drawerPanel.querySelector('[data-role="drawer-dropped-count"]');
    if (droppedCount) {
      droppedCount.textContent = String((payload.dropped || []).length);
    }

    var receipt = drawerPanel.querySelector('[data-role="drawer-receipt"]');
    if (receipt) {
      receipt.textContent = payload.receipt_no
        ? "整改单已开，回执号 " + payload.receipt_no
        : "";
      receipt.hidden = !payload.receipt_no;
    }

    refreshDrawerActions(payload);
    setRegionState(".panel--drawer", "ready");
  }

  /**
   * 抽屉里的按钮按当前状态开闭。
   *
   * 已驳回 / 已关闭是终态，不能再确认；已开单的单子也不允许撤回，只能追加
   * 关闭——按钮摆在那儿点不动，不如一开始就不让点。
   */
  function refreshDrawerActions(payload) {
    var state = payload.state || "detected";
    var confirmButton = document.querySelector("[data-role='confirm']");
    var issueButton = document.querySelector("[data-role='issue']");
    var rejectButton = document.querySelector("[data-role='reject']");
    var final = state === "rejected" || state === "closed";
    if (confirmButton) {
      confirmButton.disabled = final || state === "confirmed" || state === "issued";
      confirmButton.title =
        state === "confirmed"
          ? "这条已经确认过了"
          : state === "issued"
          ? "整改单已经开出"
          : final
          ? "这条已是终态，不能再动"
          : "确认后状态改为「已确认」";
    }
    if (issueButton) {
      issueButton.disabled = state !== "confirmed";
      issueButton.title =
        state === "confirmed"
          ? "把这条断点开成医务科整改单"
          : "先确认，才能开整改单";
    }
    if (rejectButton) {
      rejectButton.disabled = final || state === "issued";
      rejectButton.title =
        state === "issued"
          ? "整改单已开出，不允许撤回，只能追加关闭"
          : "驳回必须写理由";
    }
  }

  /* ---------- 人工动作：确认 / 驳回 / 开整改单 ---------- */

  /** 抽屉里的动作请求：带上当前断点键。 */
  function drawerBody(reason) {
    var item = drawer.item || {};
    return {
      visit_no: item.visit_no || "",
      rule_code: item.rule_code || "",
      node_kind: item.node_kind || "",
      doc_id: item.doc_id || "",
      reason: reason || ""
    };
  }

  /** 服务端错误 → 人话提示（403 单独说清「谁没权限」）。 */
  function actionError(payload, fallback) {
    var detail = payload && payload.detail;
    if (detail && detail.message) {
      return detail.message;
    }
    if (typeof detail === "string" && detail) {
      return detail;
    }
    return fallback;
  }

  /** 动作完成后回填断点墙表格里的状态（抽屉由调用方随后重拉）。 */
  function refreshAfterAction() {
    loadWall();
  }

  /** 确认一条断点（二次确认后生效）。 */
  function confirmCurrent() {
    var item = drawer.item;
    if (!item) {
      return;
    }
    askConfirm(
      "确认「" + (item.node_label || item.node_kind || "这条断点") +
        "」（" + (item.rule_clause || item.rule_code) + "）？确认后状态改为「已确认」，仍可开整改单。",
      function () {
        postAction("/api/breaks/confirm", drawerBody(remarkValue()), "确认", {
          state: "confirmed",
          label: "已确认"
        });
      }
    );
  }

  /** 驳回一条断点（理由必填）。 */
  function rejectCurrent() {
    var item = drawer.item;
    if (!item) {
      return;
    }
    var remark = document.getElementById("remark");
    var error = document.getElementById("remark-error");
    var reason = remarkValue();
    if (!reason) {
      if (error) {
        error.hidden = false;
      }
      if (remark) {
        remark.classList.add("is-invalid");
        remark.focus();
      }
      toast("驳回必须写清理由，质控科才收得下这张单", "error");
      return;
    }
    if (error) {
      error.hidden = true;
    }
    if (remark) {
      remark.classList.remove("is-invalid");
    }
    askConfirm(
      "驳回「" + (item.node_label || item.node_kind || "这条断点") +
        "」？驳回后这条不再进整改单，理由会留进审计记录。",
      function () {
        postAction("/api/breaks/reject", drawerBody(reason), "驳回", {
          state: "rejected",
          label: "已驳回"
        });
      }
    );
  }

  /** 开整改单（外发到医务科整改单系统）。 */
  function issueCurrent() {
    var item = drawer.item;
    if (!item) {
      return;
    }
    askConfirm(
      "把这条断点开成医务科整改单？开出去之后不能撤回，只能追加关闭。",
      function () {
        postAction("/api/breaks/issue", drawerBody(remarkValue()), "开整改单", {
          state: "issued",
          label: "已开单"
        });
      }
    );
  }

  /** 备注框里的文字（去掉首尾空白）。 */
  function remarkValue() {
    var remark = document.getElementById("remark");
    return remark ? remark.value.trim() : "";
  }

  /**
   * 发一次人工动作，回填结果。
   *
   * 失败一条都不吞：403 说清是谁没权限，409 说清当前状态是什么，
   * 其它错误把服务端原文摆出来。
   *
   * **乐观更新**：点了就先把界面改成新状态（``optimistic`` 参数给了目标
   * 状态时），请求失败则回滚成服务端真值并说清原因，绝不停在一个界面
   * 自说自话的错状态上——质控员分不清「没点上」和「没成」，就会再点一次。
   */
  function postAction(url, body, label, optimisticTarget) {
    var buttons = document.querySelectorAll(
      ".panel--drawer [data-role='confirm'], .panel--drawer [data-role='reject'], .panel--drawer [data-role='issue']"
    );
    Array.prototype.forEach.call(buttons, function (button) {
      button.disabled = true;
    });
    var key = keyOf(body || {});
    var target = optimisticTarget || null;

    /* 发请求 + 判成败；失败一律抛错，交给乐观更新那一层统一回滚。 */
    function request() {
      return fetch(url, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(body)
      })
        .then(function (response) {
          return response.json().then(function (payload) {
            return { ok: response.ok, status: response.status, payload: payload };
          });
        })
        .then(function (result) {
          var payload = result.payload || {};
          if (!result.ok) {
            throw new Error(actionError(payload, label + "失败（HTTP " + result.status + "）"));
          }
          /* 开单接口外发失败也回 200：body 里的 ok=false 才是真失败。
           * 可重试的已经进了待重发队列，页面要摆出来——不能让人以为单开成了。 */
          if (payload.ok === false) {
            var failure = new Error(
              payload.retryable
                ? "外发未成功，已进待重发队列"
                : label + "失败：" + (payload.summary || payload.error || "对端没受理")
            );
            failure.retryable = !!payload.retryable;
            failure.pageHint = payload.page_hint || payload.summary || "";
            throw failure;
          }
          return result;
        });
    }

    /* 乐观更新 + 回滚（逻辑在 stream.js，可被 Node 直接跑同一份）。 */
    var run =
      optimistic && window.csqcStream && window.csqcStream.runOptimisticAction
        ? window.csqcStream.runOptimisticAction({
            key: key,
            target: target,
            store: optimistic,
            request: request,
            onApply: function (patch) {
              renderOptimisticPatch(key, patch);
            },
            onRollback: function (previous, error) {
              /* 界面还原成服务端真值，并说清为什么失败。 */
              renderOptimisticPatch(key, previous);
              if (drawer.key === key) {
                showBreakpoint(key);
              }
              toast(
                error.message +
                  (error.retryable
                    ? "（稍后自动重发：" + (error.pageHint || "见待重发队列") + "）"
                    : "") +
                  "；界面已还原成服务端状态",
                error.retryable ? "warn" : "error"
              );
            }
          })
        : request().then(function (result) {
            return { ok: true, result: result };
          });

    return run
      .then(function (outcome) {
        if (!outcome.ok) {
          /* 失败已回滚并提示过，这里不再重复提示。 */
          refreshAfterAction();
          return;
        }
        var payload = (outcome.result && outcome.result.payload) || {};
        if (payload.idempotent_hit) {
          toast(
            "这张单已经开过（回执号 " + (payload.receipt_no || "见回执台账") + "），没有重复建单",
            "info"
          );
        } else if (payload.receipt_no) {
          toast(label + "完成，回执号 " + payload.receipt_no, "ok");
        } else {
          toast(label + "完成，状态已改为「" + (payload.state_label || "已确认") + "」", "ok");
        }
        refreshAfterAction();
      })
      .then(function () {
        Array.prototype.forEach.call(buttons, function (button) {
          button.disabled = false;
        });
        if (drawer.key) {
          showBreakpoint(drawer.key);
        }
      });
  }

  /* ============================================================
   * 实时连接与乐观更新
   *
   * 逻辑本身在 stream.js（不碰 DOM，可被 Node 直接跑同一份）；这里只做
   * 接线与渲染：把连接态画到页头，把服务端推来的事件变成一次取数，把
   * 「先改界面、失败还原」这条纪律落到确认 / 驳回 / 开单三个动作上。
   * ============================================================ */

  /** 乐观更新存储器（stream.js 提供）。 */
  var optimistic =
    window.csqcStream && window.csqcStream.createOptimisticStore
      ? window.csqcStream.createOptimisticStore()
      : null;

  /** 实时连接客户端。 */
  var streamClient = null;

  /** 连接态文案。 */
  var STREAM_STATUS_TEXT = {
    idle: "未连接",
    connecting: "连接中",
    connected: "已连接",
    disconnected: "已断开",
    static: "静态模式"
  };

  /** 连接态图标（矢量图标，不用 emoji）。 */
  var STREAM_STATUS_ICON = {
    idle: "i-circle-dot",
    connecting: "i-refresh",
    connected: "i-check",
    disconnected: "i-plug-off",
    static: "i-file-text"
  };

  /** 连接态的一句话说明（挂在状态标上，鼠标悬停能看见）。 */
  function streamStatusHint(status, detail) {
    if (status === "static") {
      return "静态模式：数据只取一次，不连实时通道（截图取证与排障用）";
    }
    if (status === "disconnected") {
      var retry = detail && detail.retryInMs ? Math.round(detail.retryInMs / 1000) : 0;
      return retry
        ? "已断开，" + retry + " 秒后自动重连；重连后会把断线期间的新断点补齐"
        : "已断开，正在自动重连；重连后会把断线期间的新断点补齐";
    }
    if (status === "connecting") {
      return "正在连服务…";
    }
    if (status === "connected") {
      return "已连接；断线会自动重连，并按游标补齐断线期间的新断点";
    }
    return "尚未连接";
  }

  /** 连接态渲染到页头右上角那枚状态标。 */
  function renderStreamStatus(status, detail) {
    var chip = document.querySelector("[data-role='stream-status']");
    var label = document.querySelector("[data-role='stream-status-text']");
    if (chip) {
      chip.dataset.state = status;
      chip.setAttribute("title", streamStatusHint(status, detail));
      var use = chip.querySelector("use");
      if (use) {
        var href = "#" + (STREAM_STATUS_ICON[status] || "i-circle-dot");
        use.setAttribute("href", href);
        use.setAttributeNS("http://www.w3.org/1999/xlink", "xlink:href", href);
      }
    }
    if (label) {
      label.textContent = STREAM_STATUS_TEXT[status] || status;
    }
  }

  /**
   * 服务端推来一帧。
   *
   * 推送与主动查询取的是同一份数据（服务端同一个 worker），所以这里
   * 不自己拼数据，只触发一次重新取数——页面显示的永远是服务端真值。
   */
  function handleStreamEvent(kind, payload, meta) {
    if (kind === "hello") {
      renderStreamStatus("connected", meta);
      if (payload.summary) {
        renderSummary(payload.summary);
      }
      return;
    }
    if (kind === "resync") {
      /* 断线期间漏掉的事件已超出服务端历史保留范围（或服务重启过），
       * 补不回来：老实整屏重取，别让页面停在旧数据上。 */
      loadVisits();
      loadWall();
      refreshSummary().catch(function () {});
      toast(payload.reason || "断线期间有新断点，已整屏重取", "info");
      return;
    }
    if (kind === "breakpoints") {
      /* 新断点进来：批次清单可能要加一项（投了新批次），断点墙与住院
       * 清单重取一次——推送只是「有变化」的信号，页面显示的永远是
       * 主动查询取回来的服务端真值。 */
      loadBatches().catch(function () {});
      loadWall();
      loadVisits();
      refreshSummary().catch(function () {});
      return;
    }
    if (kind === "state") {
      /* 别的页面把这条断点推进到新状态了：重取一次断点墙（状态列要跟上），
       * 抽屉开着的话也重取一次那条。推送只是「有变化」的信号，显示的
       * 永远是主动查询取回来的服务端真值。 */
      loadWall();
      if (drawer.key && payload && payload.visit_no) {
        showBreakpoint(drawer.key);
      }
      return;
    }
    if (kind === "summary") {
      renderSummary(payload);
      return;
    }
    if (kind === "source") {
      /* 单个数据源的健康状态变了：重新拉一次摘要，摘要条自己会重画。 */
      refreshSummary().catch(function () {});
      return;
    }
    if (kind === "shutdown") {
      renderStreamStatus("disconnected", { reason: "服务正在停止" });
    }
  }

  /** 起实时连接（骨架演示模式与静态模式不连）。 */
  function startStream() {
    if (!window.csqcStream || !window.csqcStream.createStream) {
      return;
    }
    streamClient = window.csqcStream.createStream({
      url: "/api/stream",
      onEvent: handleStreamEvent,
      onStatus: renderStreamStatus
    });
    streamClient.start();
    /* 页面被切走时先挂上；回到前台时连接若已断，浏览器会自动重连，
     * 这里再补一刀：状态不对就主动让它重连。 */
    document.addEventListener("visibilitychange", function () {
      if (document.visibilityState !== "visible" || !streamClient) {
        return;
      }
      var state = streamClient.state();
      if (state.status === "disconnected") {
        streamClient.start();
      }
    });
  }

  /* ---------- 乐观更新与回滚 ---------- */

  /**
   * 把乐观补丁画到断点墙与抽屉上（只管画，不管记）。
   *
   * @param {string} key 断点定位键。
   * @param {Object|null} patch 补丁；``null`` 表示回到服务端原样。
   */
  function renderOptimisticPatch(key, patch) {
    renderRows(wall.items);
    if (!patch) {
      return;
    }
    if (drawer.key === key) {
      drawer.item = Object.assign({}, drawer.item || {}, patch);
      var stateNode = document.querySelector(".panel--drawer [data-field='state']");
      if (stateNode) {
        stateNode.innerHTML = stateTag(patch.state, patch.state_label);
      }
      refreshDrawerActions({ state: patch.state, state_label: patch.state_label });
    }
  }

  function init() {
    var params = new URLSearchParams(window.location.search);
    applyState(params.get("state") || currentState());
    if (params.get("drawer") === "open") {
      openDrawer();
    }
    // ?state= 是骨架演示模式：三栏跟着全局状态摆示例，不接真实数据。
    demoMode = params.has("state");
    /* ?live=off 是静态模式：数据只取一次，不连实时通道、不轮询摘要。
     * 截图取证、打印材料、排障时用——页面不会自己在动，截出来的就是
     * 那一刻的真值（实时通道挂着时页面会一直重连，抓图抓不到稳定帧）。 */
    liveMode = params.get("live") !== "off";
    if (demoMode) {
      [".panel--visits", ".panel--wall", ".panel--drawer"].forEach(function (selector) {
        setRegionState(selector, currentState());
      });
    } else {
      setRegionState(".panel--drawer", "empty");
    }
    wireVisitList();
    wireWall();
    wireRemarkValidation();
    wireDrawerActions();
    wireBatchSelect();
    wireFilters();
    wireBulkConfirm();
    wireBulkReject();
    wireBulkIssue();
    wireBulkClear();
    wireRetryButtons();
    refreshBulkState();
    if (liveMode) {
      startSummaryPolling();
    } else {
      /* 静态模式：摘要只取一次，不排轮询。 */
      refreshSummary().catch(function () {});
      renderStreamStatus("static", {});
    }
    if (!demoMode) {
      loadFacets();
      /* 批次清单先取：取到才知道这一批是哪一批，断点墙与住院清单才说得
       * 上是同一批（顺序反了会先按「全部批次」画一遍再跳到当前批次）。 */
      loadBatches()
        .then(function () {
          loadVisits();
          loadWall();
        })
        .catch(function () {
          loadVisits();
          loadWall();
        });
      if (liveMode) {
        /* 实时连接：断线自己重连，重连后按游标补齐断线期间的新断点 */
        startStream();
      }
      // 深链：?break=<住院号>&rule=<条款号>&node=<制度节点>&doc=<文书号>
      // 直接落到那条断点的抽屉上（从整改通知或群里转过来的链接）。
      var deepVisit = params.get("break");
      var deepRule = params.get("rule");
      if (deepVisit && deepRule) {
        openBreakpointDeepLink(
          deepVisit,
          deepRule,
          params.get("node") || "",
          params.get("doc") || ""
        );
      }
    }
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", init);
  } else {
    init();
  }
})();
