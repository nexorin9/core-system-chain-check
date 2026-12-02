/* ============================================================
 * 核心制度执行链核查系统 · 制度链自绘 SVG
 *
 * 这是本产品最亮眼的一张画面：一次住院的制度执行链按时序轴画出来——
 * 横轴是时间，纵轴是制度节点分层，边是条款表声明的依赖关系，倒挂的边
 * 用告警色标出来并把箭头指反（时间往左流，箭头就往回指，一眼看出先后
 * 写反了），缺环的环节用虚线占位并标「未发生」。
 *
 * 三条纪律：
 *
 * 1. **页面不判定**——顶点与依赖边来自服务端 /api/chain/{visit_no}
 *    （建图模块建的图 + 判定内核已落库的结论），页面只负责画；
 * 2. **令牌先行**——颜色、字号、圆角一律走 design-system/default/tokens.css，
 *    代码里不写死任何色值；
 * 3. **不引图表库**——原生 SVG 自绘，缩放平移只改 viewBox，不重建 DOM，
 *    120 个节点以内保持流畅。
 * ============================================================ */

(function () {
  "use strict";

  var CHAIN_URL = "/api/chain/";

  /* 画布几何：这是「图」的尺寸，不是「样式」的尺寸。
     颜色与字号一律走令牌，这里只管图形排布。 */
  var MARGIN = { left: 156, right: 168, top: 96, bottom: 40 };
  var ROW_H = 54;
  var SUB_ROW_H = 50;
  var NODE_W = 156;
  var NODE_H = 40;
  var MIN_PLOT_W = 880;
  var MIN_ZOOM = 0.35;
  var MAX_ZOOM = 5;
  var ZOOM_STEP = 1.15;

  var SVG_NS = "http://www.w3.org/2000/svg";

  var chain = {
    visitNo: "",
    payload: null,
    layout: null,
    focus: "",
    view: { x: 0, y: 0, w: 0, h: 0 },
    dragging: null
  };

  /* ---------- 小工具 ---------- */

  function qs(selector) {
    return document.querySelector(selector);
  }

  function svgNode(name, attrs) {
    var node = document.createElementNS(SVG_NS, name);
    Object.keys(attrs || {}).forEach(function (key) {
      node.setAttribute(key, attrs[key]);
    });
    return node;
  }

  /** 读设计令牌：形状类属性（圆角等）从令牌里取，不在代码里写死数值。 */
  function token(name, fallback) {
    var value = getComputedStyle(document.documentElement).getPropertyValue(name);
    value = String(value || "").trim();
    return value || fallback;
  }

  /** 「2026-11-28 09:30:00」→ 毫秒时间戳；解析不了返回 null。 */
  function parseTime(text) {
    var value = String(text || "").trim();
    if (!value) {
      return null;
    }
    var stamp = Date.parse(value.replace(" ", "T"));
    return isNaN(stamp) ? null : stamp;
  }

  /** 「2026-11-28 09:30:00」→「11-28 09:30」。 */
  function shortTime(stamp) {
    var value = String(stamp || "");
    return value.length >= 16 ? value.slice(5, 16) : value;
  }

  function clamp(value, low, high) {
    return Math.min(high, Math.max(low, value));
  }

  /* ---------- 布局 ---------- */

  /**
   * 排布一次住院的链图。
   *
   * 横轴按时间线性映射；纵轴按服务端给的层号（lane）排——一层是**一种制度
   * 节点**，同一种文书的多份记录落在同一行，沿时间轴一字排开。同一行里两份
   * 文书挤在一起时下挪一格，不叠着盖住。缺环占位没有自己的时间，锚在上游
   * 文书那一刻：「本该在这儿却没发生」的位置就是上游发生的那一刻。
   */
  function computeLayout(payload) {
    var axis = payload.axis || { min: "", max: "", ticks: [] };
    var min = parseTime(axis.min);
    var max = parseTime(axis.max);
    if (min === null) {
      min = Date.now();
    }
    if (max === null || max <= min) {
      max = min + 3600000;
    }

    var canvas = qs(".chain__canvas");
    var available = canvas ? canvas.clientWidth : 0;
    var plotW = Math.max(
      MIN_PLOT_W,
      available - MARGIN.left - MARGIN.right - 2 * 12
    );

    var nodes = (payload.nodes || []).map(function (node) {
      var copy = {};
      Object.keys(node).forEach(function (key) {
        copy[key] = node[key];
      });
      var stamp = parseTime(node.event_time || node.anchor_time || "");
      var ratio = stamp === null ? 0 : (stamp - min) / (max - min);
      copy.x = MARGIN.left + ratio * plotW;
      copy.lane = node.lane || 0;
      return copy;
    });

    // —— 纵向分层：一层一种制度节点 ——
    var lanes = {};
    nodes.forEach(function (node) {
      if (!lanes[node.lane]) {
        lanes[node.lane] = [];
      }
      lanes[node.lane].push(node);
    });
    var laneOrder = Object.keys(lanes)
      .map(function (key) {
        return Number(key);
      })
      .sort(function (a, b) {
        return a - b;
      });

    var laneTop = {};
    var laneHeight = {};
    var cursor = MARGIN.top;
    laneOrder.forEach(function (lane) {
      var members = lanes[lane].slice().sort(function (a, b) {
        return a.x - b.x;
      });
      var sub = 0;
      var lastRight = null;
      members.forEach(function (node) {
        if (lastRight !== null && node.x - NODE_W / 2 < lastRight + 8) {
          sub += 1;
        } else {
          sub = 0;
        }
        node.subRow = sub;
        node.y = cursor + sub * SUB_ROW_H + NODE_H / 2 + 2;
        lastRight = node.x + NODE_W / 2;
      });
      laneTop[lane] = cursor;
      laneHeight[lane] = Math.max(ROW_H, (sub + 1) * SUB_ROW_H + NODE_H + 12);
      cursor += laneHeight[lane];
    });

    var byId = {};
    nodes.forEach(function (node) {
      byId[node.id] = node;
    });

    var edges = [];
    (payload.edges || []).forEach(function (edge) {
      var source = byId[edge.source];
      var target = byId[edge.target];
      if (!source || !target) {
        return;
      }
      var copy = {};
      Object.keys(edge).forEach(function (key) {
        copy[key] = edge[key];
      });
      copy.sourceNode = source;
      copy.targetNode = target;
      copy.d = edgePath(source, target);
      copy.midX = (source.x + target.x) / 2;
      copy.midY = (source.y + target.y) / 2;
      edges.push(copy);
    });

    return {
      nodes: nodes,
      edges: edges,
      chains: payload.chains || [],
      axis: axis,
      laneTop: laneTop,
      laneHeight: laneHeight,
      laneCount: laneOrder.length,
      plotWidth: plotW,
      width: MARGIN.left + plotW + MARGIN.right,
      height: cursor + MARGIN.bottom
    };
  }

  /** 两点之间的贝塞尔：箭头方向跟着依赖方向走，倒挂时自然往回指。 */
  function edgePath(source, target) {
    var x1 = source.x + NODE_W / 2;
    var y1 = source.y;
    var x2 = target.x + NODE_W / 2;
    var y2 = target.y;
    var direction = x2 >= x1 ? 1 : -1;
    var bend = Math.max(36, Math.abs(x2 - x1) * 0.45);
    return (
      "M " + x1 + " " + y1 +
      " C " + (x1 + bend * direction) + " " + y1 +
      ", " + (x2 - bend * direction) + " " + y2 +
      ", " + x2 + " " + y2
    );
  }

  /* ---------- 绘制 ---------- */

  function render(payload) {
    var svg = qs("#chain-svg");
    if (!svg) {
      return;
    }
    chain.layout = computeLayout(payload);
    chain.focus = "";

    while (svg.firstChild) {
      svg.removeChild(svg.firstChild);
    }

    var layout = chain.layout;
    svg.setAttribute("width", String(layout.width));
    svg.setAttribute("height", String(layout.height));
    svg.setAttribute("viewBox", "0 0 " + layout.width + " " + layout.height);
    svg.dataset.nodes = String(layout.nodes.length);
    svg.dataset.edges = String(layout.edges.length);
    svg.dataset.visit = payload.visit_no || "";

    svg.appendChild(buildDefs());
    svg.appendChild(buildBands(layout));
    svg.appendChild(buildAxis(layout));
    svg.appendChild(buildEdges(layout));
    svg.appendChild(buildNodes(layout));

    chain.view = { x: 0, y: 0, w: layout.width, h: layout.height };
    applyView();
  }

  /** 箭头与网格的定义。颜色继承令牌（marker 在同一文档里，能取到 CSS 变量）。 */
  function buildDefs() {
    var defs = svgNode("defs", {});
    [
      { id: "chain-arrow", cls: "chain-arrow" },
      { id: "chain-arrow-inverted", cls: "chain-arrow--inverted" },
      { id: "chain-arrow-missing", cls: "chain-arrow--missing" }
    ].forEach(function (item) {
      var marker = svgNode("marker", {
        id: item.id,
        class: item.cls,
        viewBox: "0 0 10 10",
        refX: "9",
        refY: "5",
        markerWidth: "8",
        markerHeight: "8",
        orient: "auto-start-reverse"
      });
      marker.appendChild(svgNode("path", { d: "M 0 0 L 10 5 L 0 10 z" }));
      defs.appendChild(marker);
    });
    return defs;
  }

  /** 制度链分层：左侧链名 + 层间分隔线。 */
  function buildBands(layout) {
    var group = svgNode("g", { class: "chain__bands" });
    layout.chains.forEach(function (item, index) {
      var top = layout.laneTop[item.first_lane];
      var height = 0;
      for (var offset = 0; offset < item.lane_count; offset += 1) {
        height += layout.laneHeight[item.first_lane + offset] || 0;
      }
      if (top === undefined) {
        return;
      }
      if (index % 2 === 1) {
        group.appendChild(
          svgNode("rect", {
            class: "chain__band",
            x: MARGIN.left - 8,
            y: top,
            width: layout.width - MARGIN.left - MARGIN.right + 16,
            height: height
          })
        );
      }
      var label = svgNode("text", {
        class: "chain__band-label",
        x: MARGIN.left - 20,
        y: top + height / 2 + 4,
        "text-anchor": "end"
      });
      label.textContent = item.name;
      group.appendChild(label);
      var count = svgNode("text", {
        class: "chain__band-count",
        x: MARGIN.left - 20,
        y: top + height / 2 + 20,
        "text-anchor": "end"
      });
      count.textContent = item.node_count + " 环节 / " + item.edge_count + " 依赖";
      group.appendChild(count);
    });
    return group;
  }

  /**
   * 时间轴：刻度 + 竖向网格线。
   *
   * 刻度画在**顶部**：一次住院几十个节点时画布要往下滚，时间刻度放顶上才
   * 一直看得见——滚到哪一环都知道它落在什么时候。
   */
  function buildAxis(layout) {
    var group = svgNode("g", { class: "chain__axis" });
    var axis = layout.axis || { ticks: [] };
    var min = parseTime(axis.min);
    var max = parseTime(axis.max);
    (axis.ticks || []).forEach(function (tick) {
      var stamp = parseTime(tick.time);
      if (stamp === null || min === null || max === null || max <= min) {
        return;
      }
      var x = MARGIN.left + ((stamp - min) / (max - min)) * layout.plotWidth;
      group.appendChild(
        svgNode("line", {
          class: "chain__grid",
          x1: x,
          y1: MARGIN.top - 14,
          x2: x,
          y2: layout.height - MARGIN.bottom + 8
        })
      );
      var label = svgNode("text", {
        class: "chain__tick",
        x: x,
        y: MARGIN.top - 26,
        "text-anchor": "middle"
      });
      label.textContent = tick.label;
      group.appendChild(label);
    });
    var caption = svgNode("text", {
      class: "chain__axis-caption",
      x: MARGIN.left,
      y: MARGIN.top - 46
    });
    caption.textContent = "时间轴（横轴）· 制度链分层（纵轴）· 箭头指向条款要求的先后";
    group.appendChild(caption);
    return group;
  }

  /** 依赖边：倒挂的边用告警色 + 反向箭头，缺环的边用虚线。 */
  function buildEdges(layout) {
    var group = svgNode("g", { class: "chain__edges" });
    layout.edges.forEach(function (edge) {
      var classes = ["chain-edge"];
      if (edge.inverted) {
        classes.push("chain-edge--inverted");
      }
      if (edge.missing_link) {
        classes.push("chain-edge--missing");
      }
      var marker = edge.inverted
        ? "url(#chain-arrow-inverted)"
        : edge.missing_link
          ? "url(#chain-arrow-missing)"
          : "url(#chain-arrow)";
      var path = svgNode("path", {
        class: classes.join(" "),
        d: edge.d,
        "data-edge-id": edge.id,
        "marker-end": marker
      });
      var title = svgNode("title", {});
      title.textContent =
        edge.rule_codes.join("、") + "：" + (edge.relation_label || edge.relation) +
        (edge.inverted ? "（倒挂）" : "") +
        (edge.basis_clause ? "｜" + edge.basis_clause : "");
      path.appendChild(title);
      group.appendChild(path);

      if (edge.inverted) {
        var label = svgNode("text", {
          class: "chain-edge__label",
          x: edge.midX,
          y: edge.midY - 6,
          "text-anchor": "middle"
        });
        label.textContent = "倒挂";
        group.appendChild(label);
      }
    });
    return group;
  }

  /** 节点：已发生 / 补记 / 未发生（虚线占位）/ 归位不确定。 */
  function buildNodes(layout) {
    var group = svgNode("g", { class: "chain__nodes" });
    var rx = token("--radius-md", "6px");
    layout.nodes.forEach(function (node) {
      var classes = ["chain-node", "chain-node--" + (node.state || "happened")];
      var item = svgNode("g", {
        class: classes.join(" "),
        "data-node-id": node.id,
        "data-state": node.state || "happened",
        tabindex: "0",
        role: "button",
        "aria-label": node.label + " " + (node.state_label || "")
      });
      item.appendChild(
        svgNode("rect", {
          class: "chain-node__box",
          x: node.x,
          y: node.y - NODE_H / 2,
          width: NODE_W,
          height: NODE_H,
          rx: rx
        })
      );
      var label = svgNode("text", {
        class: "chain-node__label",
        x: node.x + 12,
        y: node.y - 4
      });
      label.textContent = node.label || "";
      item.appendChild(label);

      var meta = svgNode("text", {
        class: "chain-node__meta",
        x: node.x + 12,
        y: node.y + 14
      });
      meta.textContent =
        node.state === "missing"
          ? "未发生"
          : node.state === "uncertain"
            ? "归位不确定，需人工指定"
            : (node.doc_id || "") + (node.event_time ? " · " + shortTime(node.event_time) : "");
      item.appendChild(meta);

      var title = svgNode("title", {});
      title.textContent =
        node.label + "｜" + (node.state_label || "") +
        (node.doc_id ? "｜" + node.doc_id : "") +
        (node.event_time ? "｜" + node.event_time : "") +
        (node.staff_code ? "｜工号 " + node.staff_code : "") +
        (node.placement_basis ? "｜" + node.placement_basis : "");
      item.appendChild(title);

      group.appendChild(item);
    });
    return group;
  }

  /* ---------- 聚焦 ---------- */

  /**
   * 某节点的上下游证据链（无向传递闭包）。
   *
   * 上下游都算：往前看是「这一步本该由哪一步喂出来」，往后看是「这一步断了
   * 会连累哪几步」。质控员点一个节点，要能一眼看到这一环牵动的整条链。
   */
  function relatedNodes(nodeId) {
    var result = {};
    if (!nodeId || !chain.payload) {
      return result;
    }
    result[nodeId] = true;
    var changed = true;
    var edges = chain.payload.edges || [];
    while (changed) {
      changed = false;
      edges.forEach(function (edge) {
        if (result[edge.source] && !result[edge.target]) {
          result[edge.target] = true;
          changed = true;
        }
        if (result[edge.target] && !result[edge.source]) {
          result[edge.source] = true;
          changed = true;
        }
      });
    }
    return result;
  }

  /** 点节点：高亮它的上下游，其余降透明度；再点一次或点空白处取消。 */
  function applyFocus(nodeId) {
    chain.focus = chain.focus === nodeId ? "" : nodeId;
    var related = relatedNodes(chain.focus);
    var svg = qs("#chain-svg");
    if (!svg) {
      return;
    }
    var groups = svg.querySelectorAll(".chain-node");
    Array.prototype.forEach.call(groups, function (group) {
      var id = group.getAttribute("data-node-id");
      var active = chain.focus && related[id];
      group.classList.toggle("is-focused", Boolean(active));
      group.classList.toggle("is-dimmed", Boolean(chain.focus) && !active);
    });
    var paths = svg.querySelectorAll(".chain-edge");
    Array.prototype.forEach.call(paths, function (path) {
      var id = path.getAttribute("data-edge-id");
      var edge = null;
      (chain.payload.edges || []).forEach(function (item) {
        if (item.id === id) {
          edge = item;
        }
      });
      var active = chain.focus && edge && related[edge.source] && related[edge.target];
      path.classList.toggle("is-focused", Boolean(active));
      path.classList.toggle("is-dimmed", Boolean(chain.focus) && !active);
    });
    var tip = qs("[data-role='chain-focus']");
    if (tip) {
      if (!chain.focus) {
        tip.textContent = "点一个节点看它的上下游证据链。";
        tip.hidden = false;
        return;
      }
      var node = null;
      (chain.layout.nodes || []).forEach(function (item) {
        if (item.id === chain.focus) {
          node = item;
        }
      });
      var count = Object.keys(related).length;
      tip.textContent = node
        ? "已聚焦「" + node.label + "」：连带 " + count + " 个节点（上下游证据链）。再点一次取消。"
        : "已聚焦 " + count + " 个节点。";
      tip.hidden = false;
    }
  }

  /* ---------- 缩放与平移 ---------- */

  function applyView() {
    var svg = qs("#chain-svg");
    if (!svg) {
      return;
    }
    svg.setAttribute(
      "viewBox",
      chain.view.x + " " + chain.view.y + " " + chain.view.w + " " + chain.view.h
    );
    var readout = qs("[data-role='chain-zoom']");
    if (readout) {
      var ratio = chain.layout ? chain.layout.width / chain.view.w : 1;
      readout.textContent = "缩放 " + Math.round(ratio * 100) + "%";
    }
  }

  /** 客户端坐标 → SVG 用户坐标。 */
  function toUser(clientX, clientY) {
    var svg = qs("#chain-svg");
    if (!svg || !chain.view.w) {
      return { x: 0, y: 0 };
    }
    var rect = svg.getBoundingClientRect();
    var scale = rect.width ? chain.view.w / rect.width : 1;
    return {
      x: chain.view.x + (clientX - rect.left) * scale,
      y: chain.view.y + (clientY - rect.top) * scale
    };
  }

  /** 以某个点为锚缩放：滚轮缩放时那个点不动，手指/鼠标压着的地方不跑。 */
  function zoomAt(userX, userY, factor) {
    var view = chain.view;
    var width = clamp(view.w * factor, chain.layout.width * MIN_ZOOM, chain.layout.width * MAX_ZOOM);
    var ratio = width / view.w;
    var height = view.h * ratio;
    var fx = (userX - view.x) / view.w;
    var fy = (userY - view.y) / view.h;
    view.x = userX - fx * width;
    view.y = userY - fy * height;
    view.w = width;
    view.h = height;
    applyView();
  }

  /** 复位：整张图重新铺满画布。 */
  function resetView() {
    if (!chain.layout) {
      return;
    }
    chain.view = { x: 0, y: 0, w: chain.layout.width, h: chain.layout.height };
    applyView();
  }

  /* ---------- 取数与开关 ---------- */

  function setChainState(name) {
    var panel = qs("#chain");
    if (panel) {
      panel.dataset.regionState = name;
    }
  }

  /** 打开链图：拉一次 /api/chain/{visit_no}，画出来。 */
  function openChain(visitNo) {
    if (!visitNo) {
      return Promise.resolve();
    }
    chain.visitNo = visitNo;
    var panel = qs("#chain");
    if (panel) {
      panel.hidden = false;
    }
    document.body.dataset.chain = "open";
    setChainState("loading");
    var desc = qs("[data-role='chain-desc']");
    if (desc) {
      desc.textContent = "住院号 " + visitNo + "：正在取回制度执行链……";
    }
    return fetch(CHAIN_URL + encodeURIComponent(visitNo), {
      headers: { Accept: "application/json" }
    })
      .then(function (response) {
        if (!response.ok) {
          throw new Error("制度链接口返回 " + response.status);
        }
        return response.json();
      })
      .then(function (payload) {
        chain.payload = payload;
        var counts = payload.counts || {};
        if (desc) {
          desc.textContent =
            "住院号 " + payload.visit_no + "：" + (counts.nodes || 0) + " 个制度节点、 " +
            (counts.edges || 0) + " 条依赖边、 " + (counts.inverted || 0) + " 处倒挂、 " +
            (counts.missing || 0) + " 处未发生（条款表版本 " + (payload.clause_version || "") + "）。";
        }
        if (!payload.nodes || !payload.nodes.length) {
          setChainState("empty");
          return;
        }
        setChainState("ready");
        render(payload);
        var tip = qs("[data-role='chain-focus']");
        if (tip) {
          tip.textContent = "点一个节点看它的上下游证据链。";
          tip.hidden = false;
        }
      })
      .catch(function (error) {
        setChainState("error");
        var text = qs("#chain .region--error .state__desc");
        if (text) {
          text.textContent =
            "制度执行链取不到：" + error.message +
            "。请让信息科核对只读视图与批次投递目录。";
        }
      });
  }

  /** 收起链图。 */
  function closeChain() {
    var panel = qs("#chain");
    if (panel) {
      panel.hidden = true;
    }
    document.body.dataset.chain = "closed";
  }

  /* ---------- 事件接线 ---------- */

  function wireChain() {
    var panel = qs("#chain");
    if (!panel) {
      return;
    }

    var close = qs("[data-role='chain-close']");
    if (close) {
      close.addEventListener("click", closeChain);
    }
    var reset = qs("[data-role='chain-reset']");
    if (reset) {
      reset.addEventListener("click", resetView);
    }
    var zoomIn = qs("[data-role='chain-zoom-in']");
    if (zoomIn) {
      zoomIn.addEventListener("click", function () {
        if (!chain.layout) {
          return;
        }
        zoomAt(
          chain.view.x + chain.view.w / 2,
          chain.view.y + chain.view.h / 2,
          1 / ZOOM_STEP
        );
      });
    }
    var zoomOut = qs("[data-role='chain-zoom-out']");
    if (zoomOut) {
      zoomOut.addEventListener("click", function () {
        if (!chain.layout) {
          return;
        }
        zoomAt(
          chain.view.x + chain.view.w / 2,
          chain.view.y + chain.view.h / 2,
          ZOOM_STEP
        );
      });
    }

    var svg = qs("#chain-svg");
    if (!svg) {
      return;
    }

    // 点节点：聚焦上下游；点空白：取消聚焦。
    svg.addEventListener("click", function (event) {
      var group = event.target.closest(".chain-node");
      if (group) {
        applyFocus(group.getAttribute("data-node-id"));
        return;
      }
      if (chain.focus) {
        applyFocus(chain.focus);
      }
    });

    // 键盘可达：节点可聚焦，Enter / 空格同样能聚焦。
    svg.addEventListener("keydown", function (event) {
      if (event.key !== "Enter" && event.key !== " ") {
        return;
      }
      var group = event.target.closest(".chain-node");
      if (!group) {
        return;
      }
      event.preventDefault();
      applyFocus(group.getAttribute("data-node-id"));
    });

    // 滚轮缩放：不让页面跟着滚。
    svg.addEventListener(
      "wheel",
      function (event) {
        if (!chain.layout) {
          return;
        }
        event.preventDefault();
        var point = toUser(event.clientX, event.clientY);
        var factor = event.deltaY < 0 ? 1 / ZOOM_STEP : ZOOM_STEP;
        zoomAt(point.x, point.y, factor);
      },
      { passive: false }
    );

    // 拖拽平移：按下记起点，移动改 viewBox，抬起收尾。
    svg.addEventListener("pointerdown", function (event) {
      if (!chain.layout || event.button !== 0) {
        return;
      }
      chain.dragging = {
        startX: event.clientX,
        startY: event.clientY,
        viewX: chain.view.x,
        viewY: chain.view.y
      };
      svg.classList.add("is-panning");
    });
    svg.addEventListener("pointermove", function (event) {
      if (!chain.dragging || !chain.layout) {
        return;
      }
      var rect = svg.getBoundingClientRect();
      var scale = rect.width ? chain.view.w / rect.width : 1;
      chain.view.x = chain.dragging.viewX - (event.clientX - chain.dragging.startX) * scale;
      chain.view.y = chain.dragging.viewY - (event.clientY - chain.dragging.startY) * scale;
      applyView();
    });
    function endDrag() {
      chain.dragging = null;
      svg.classList.remove("is-panning");
    }
    svg.addEventListener("pointerup", endDrag);
    svg.addEventListener("pointercancel", endDrag);
    svg.addEventListener("pointerleave", endDrag);

    document.addEventListener("keydown", function (event) {
      if (event.key === "Escape" && document.body.dataset.chain === "open") {
        closeChain();
      }
    });

    // 入口按钮：断点墙上打开当前住院的链图。
    var opener = qs("[data-role='chain-open']");
    if (opener) {
      opener.addEventListener("click", function () {
        var visitNo = opener.getAttribute("data-visit-no") || "";
        if (visitNo) {
          openChain(visitNo);
        }
      });
    }

    // 左栏选住院：同步链图入口按钮上的住院号。
    document.addEventListener("csqc:visit-selected", function (event) {
      var visitNo = (event.detail && event.detail.visitNo) || "";
      if (opener) {
        opener.setAttribute("data-visit-no", visitNo);
        opener.disabled = !visitNo;
      }
    });
  }

  function init() {
    wireChain();
    // 支持 /?chain=<住院号> 直接打开某一住院的链图（截图与现场排查用）；
    // 再带 &focus=<节点 id> 可以直接把视线落到某一环上（把「这一环」发给
    // 同事看时，链接里就带着聚焦点）。
    var params = new URLSearchParams(window.location.search);
    var visitNo = params.get("chain");
    if (visitNo) {
      openChain(visitNo).then(function () {
        var focus = params.get("focus");
        if (focus) {
          applyFocus(focus);
        }
      });
    }
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", init);
  } else {
    init();
  }

  window.csqcChain = {
    open: openChain,
    close: closeChain,
    reset: resetView,
    state: chain
  };
})();
