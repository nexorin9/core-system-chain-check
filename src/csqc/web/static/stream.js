/* ============================================================
 * 核心制度执行链核查系统 · 实时连接与乐观更新
 *
 * 这是「常驻服务 + 浏览器实时页」形态能否在院内网活下来的关键两件事，
 * 单独放一个文件：主屏脚本（app.js）已经很大，这两件事逻辑独立、可测，
 * 不该再往里塞。
 *
 * 1. **断线重连**——院内网里网线被碰掉、笔记本合盖、交换机重启都很常见。
 *    连接断了要自己爬起来，且**不能漏**：每条事件带一个自增序号（服务端
 *    写在 SSE 的 ``id:`` 字段里），页面记下最后收到的序号，重连时带着
 *    游标回去，服务端把这中间漏掉的几条补给它。补不全时服务端给一帧
 *    ``resync``，页面整屏重取——宁可多取一次，也不能停在旧数据上。
 *    重连间隔按指数退避（1s → 2s → 4s → 8s → 16s → 30s 封顶），
 *    免得服务重启时几十个页面一起猛冲。
 *
 * 2. **乐观更新与回滚**——质控员点「确认」之后希望立刻看到状态变了，
 *    不然等一个来回，人会以为没点上，于是再点一次。做法是先在界面上
 *    把状态改成「已确认」，请求失败时**把界面还原成服务端的真值**并说清
 *    原因，绝不停在一个自说自话的错状态上。
 *
 * 这个文件不依赖任何前端框架，也不直接摸 DOM：状态变化通过回调交给
 * app.js 去渲染。这样同一份逻辑能被 Node 直接跑起来做契约核验
 * （scripts/verify_stream_contract.cjs），不必依赖浏览器环境。
 * ============================================================ */

(function (root, factory) {
  "use strict";
  var api = factory();
  /* 浏览器：挂到 window 上给 app.js 用；Node：导出给契约核验脚本用 */
  if (typeof module === "object" && module && module.exports) {
    module.exports = api;
  }
  if (root) {
    root.csqcStream = api;
  }
})(typeof window !== "undefined" ? window : null, function () {
  "use strict";

  /**
   * 重连退避阶梯（毫秒）。
   *
   * 第 1 次断线 1 秒后重连，之后每次翻倍，30 秒封顶。封顶的意义在于：
   * 服务重启期间所有页面都在等，阶梯太陡会变成一群页面同时撞门。
   */
  var BACKOFF_MS = [1000, 2000, 4000, 8000, 16000, 30000];

  /** 服务端会推的事件名（``hello`` / ``resync`` / ``shutdown`` 也在内）。 */
  var EVENT_KINDS = [
    "hello",
    "breakpoints",
    "state",
    "summary",
    "source",
    "resync",
    "shutdown"
  ];

  /**
   * 退避时长。
   *
   * @param {number} attempt 第几次重连（从 0 起）。
   * @param {Array<number>} schedule 退避阶梯。
   * @returns {number} 等待毫秒数。
   */
  function backoffDelay(attempt, schedule) {
    var steps = schedule && schedule.length ? schedule : BACKOFF_MS;
    var index = Math.min(Math.max(attempt, 0), steps.length - 1);
    return steps[index];
  }

  /**
   * 事件流客户端：连上、断了自己爬起来、按游标补拉。
   *
   * @param {Object} options 配置。
   * @param {string} [options.url] SSE 地址。
   * @param {Function} [options.onEvent] 收到一帧时回调 (kind, payload, meta)。
   * @param {Function} [options.onStatus] 连接态变化时回调 (status, detail)。
   * @param {Function} [options.EventSourceImpl] SSE 构造器（测试可替换）。
   * @param {Function} [options.setTimeoutImpl] 定时器（测试可替换）。
   * @param {Function} [options.clearTimeoutImpl] 清除定时器（测试可替换）。
   * @param {Array<number>} [options.backoff] 退避阶梯。
   * @returns {Object} 客户端。
   */
  function createStream(options) {
    var opts = options || {};
    var url = opts.url || "/api/stream";
    var onEvent = opts.onEvent || function () {};
    var onStatus = opts.onStatus || function () {};
    var EventSourceImpl =
      opts.EventSourceImpl ||
      (typeof window !== "undefined" ? window.EventSource : null);
    var setTimeoutImpl = opts.setTimeoutImpl || setTimeout;
    var clearTimeoutImpl = opts.clearTimeoutImpl || clearTimeout;
    var schedule = opts.backoff || BACKOFF_MS;

    var source = null;
    var timer = null;
    var cursor = 0;
    var attempt = 0;
    var stopped = true;
    var status = "idle";

    /** 连接态：connecting / connected / disconnected / idle。 */
    function setStatus(next, detail) {
      status = next;
      onStatus(next, detail || {});
    }

    /** 拼地址：带上游标，服务端据此补拉断线期间漏掉的事件。 */
    function buildUrl() {
      if (!cursor) {
        return url;
      }
      return (
        url +
        (url.indexOf("?") === -1 ? "?" : "&") +
        "cursor=" +
        encodeURIComponent(String(cursor))
      );
    }

    /** 收到一帧：记住序号，再交给上层。 */
    function handleFrame(kind, payload, id) {
      var body = payload || {};
      if (kind === "hello" && body.latest_seq !== undefined) {
        var latest = parseInt(body.latest_seq, 10);
        if (!isNaN(latest) && latest < cursor) {
          /* 服务重启过：事件序号从头开始，旧的游标补不到东西。
           * 清掉游标并请上层整屏重取——宁可多取一次，也不能停在旧数据上。 */
          cursor = 0;
          onEvent(
            "resync",
            { reason: "服务已重启，断点清单已整屏重取" },
            { id: "", cursor: 0 }
          );
          return;
        }
      }
      if (id && kind !== "hello") {
        /* hello 帧的 id 只作参考，不推进游标：重连时服务端紧接着要补拉
         * 断线期间那几条，若先把游标跳到最新，补拉中途再断就会漏掉它们。 */
        var parsed = parseInt(id, 10);
        if (!isNaN(parsed) && parsed > cursor) {
          cursor = parsed;
        }
      }
      onEvent(kind, body, { id: id || "", cursor: cursor });
    }

    /** 连一次。 */
    function open() {
      if (stopped) {
        return;
      }
      setStatus("connecting", { attempt: attempt, cursor: cursor });
      var es;
      try {
        es = new EventSourceImpl(buildUrl());
      } catch (error) {
        scheduleReconnect(error && error.message ? error.message : "连接建立失败");
        return;
      }
      source = es;
      es.onopen = function () {
        attempt = 0;
        setStatus("connected", { cursor: cursor });
      };
      es.onerror = function () {
        drop("连接中断");
      };
      EVENT_KINDS.forEach(function (kind) {
        es.addEventListener(kind, function (event) {
          var payload = {};
          try {
            payload = JSON.parse((event && event.data) || "{}");
          } catch (parseError) {
            payload = {};
          }
          handleFrame(kind, payload, (event && event.lastEventId) || "");
        });
      });
    }

    /** 连接断了：关掉旧连接，按退避阶梯排下一次重连。 */
    function drop(reason) {
      if (stopped) {
        return;
      }
      if (source) {
        try {
          source.close();
        } catch (closeError) {
          /* 关不上就算了，下面已经把引用清掉 */
        }
        source = null;
      }
      setStatus("disconnected", { reason: reason, attempt: attempt, cursor: cursor });
      scheduleReconnect(reason);
    }

    /** 排下一次重连。 */
    function scheduleReconnect(reason) {
      if (stopped) {
        return;
      }
      var delay = backoffDelay(attempt, schedule);
      attempt += 1;
      if (timer) {
        clearTimeoutImpl(timer);
      }
      timer = setTimeoutImpl(function () {
        timer = null;
        open();
      }, delay);
      setStatus("disconnected", {
        reason: reason || "",
        attempt: attempt,
        retryInMs: delay,
        cursor: cursor
      });
    }

    return {
      /** 起连接（可重复调用；已在连则忽略）。 */
      start: function () {
        if (!stopped) {
          return;
        }
        if (!EventSourceImpl) {
          setStatus("disconnected", { reason: "当前环境不支持 SSE 连接" });
          return;
        }
        stopped = false;
        attempt = 0;
        open();
      },
      /** 停连接（页面卸载时调用；停了不再自动重连）。 */
      stop: function () {
        stopped = true;
        if (timer) {
          clearTimeoutImpl(timer);
          timer = null;
        }
        if (source) {
          try {
            source.close();
          } catch (closeError) {
            /* 忽略 */
          }
          source = null;
        }
        setStatus("idle", { cursor: cursor });
      },
      /** 当前游标（最后收到的事件序号）。 */
      cursor: function () {
        return cursor;
      },
      /** 连接态快照（自检与界面显示用）。 */
      state: function () {
        return { status: status, cursor: cursor, attempt: attempt, stopped: stopped };
      }
    };
  }

  /**
   * 乐观更新存储器：先改界面，失败时还原成服务端真值。
   *
   * 键是断点定位键（住院号 + 条款号 + 制度节点 + 文书号），值是**叠加在
   * 服务端数据上的补丁**（比如状态改成「已确认」）。``rollback`` 返回
   * 之前的补丁（``null`` 表示之前没有补丁，即回到服务端原样）。
   *
   * @returns {Object} 存储器。
   */
  function createOptimisticStore() {
    var entries = {};

    return {
      /**
       * 记一次乐观更新。
       *
       * @param {string} key 断点定位键。
       * @param {Object} patch 叠加补丁。
       * @returns {Object} 令牌（含回滚要用的 previous）。
       */
      apply: function (key, patch) {
        /* 回滚目标 = 这一次改动之前界面显示的东西：
         * 有补丁就回到那个补丁，没有补丁就回到服务端原样。
         * 连着改两次时要记住**上一次**的补丁——回滚得退回去，不是跳到
         * 服务端原样（那会把中间那次改动抹掉）。 */
        var previous = Object.prototype.hasOwnProperty.call(entries, key)
          ? entries[key].next
          : null;
        entries[key] = { previous: previous, next: patch };
        return { key: key, previous: previous };
      },

      /**
       * 回滚一次乐观更新（请求失败时调用）。
       *
       * @param {string} key 断点定位键。
       * @returns {Object|null} 回滚后界面该显示的补丁；``null`` 表示服务端原样。
       */
      rollback: function (key) {
        if (!Object.prototype.hasOwnProperty.call(entries, key)) {
          return null;
        }
        var entry = entries[key];
        if (entry.previous) {
          /* 回到上一个补丁（界面上仍显示补丁状态，不是服务端原样）。 */
          entries[key] = { previous: null, next: entry.previous };
          return entry.previous;
        }
        delete entries[key];
        return null;
      },

      /**
       * 确认这次乐观更新（请求成功后调用；随后由服务端数据接管）。
       *
       * @param {string} key 断点定位键。
       */
      commit: function (key) {
        delete entries[key];
      },

      /**
       * 取当前补丁（渲染时叠加在服务端数据上）。
       *
       * @param {string} key 断点定位键。
       * @returns {Object|null} 补丁。
       */
      peek: function (key) {
        return Object.prototype.hasOwnProperty.call(entries, key)
          ? entries[key].next
          : null;
      },

      /** 当前还有哪些键带着乐观补丁。 */
      keys: function () {
        return Object.keys(entries);
      },

      /** 清空（整屏重取时用：服务端数据已经是最新的，补丁不再需要）。 */
      clear: function () {
        entries = {};
      }
    };
  }

  /**
   * 带乐观更新的动作执行：先改界面 → 发请求 → 成功作废、失败回滚。
   *
   * 之所以抽成独立函数（而不是散在页面脚本里）：这条纪律必须能被**测**。
   * 失败时界面要回到服务端真值并说清原因，绝不停在一个自说自话的错状态
   * 上——质控员分不清「没点上」和「没成」，就会再点一次。
   *
   * @param {Object} options 配置。
   * @param {string} options.key 断点定位键。
   * @param {Object} [options.target] 乐观补丁（状态 / 文案）。
   * @param {Object} [options.store] 乐观更新存储器。
   * @param {Function} options.request 发请求，返回 Promise。
   * @param {Function} [options.onApply] 乐观更新已画到界面时回调。
   * @param {Function} [options.onCommit] 请求成功时回调。
   * @param {Function} [options.onRollback] 请求失败、已回滚时回调。
   * @returns {Promise<Object>} {ok, result} 或 {ok: false, error, previous}。
   */
  function runOptimisticAction(options) {
    var opts = options || {};
    var key = opts.key || "";
    var target = opts.target || null;
    var store = opts.store || null;
    var request =
      opts.request ||
      function () {
        return Promise.resolve(null);
      };
    var onApply = opts.onApply || function () {};
    var onCommit = opts.onCommit || function () {};
    var onRollback = opts.onRollback || function () {};

    if (store && target) {
      store.apply(key, target);
      onApply(target);
    }
    return Promise.resolve()
      .then(function () {
        return request();
      })
      .then(function (result) {
        if (store) {
          store.commit(key);
        }
        onCommit(result);
        return { ok: true, result: result };
      })
      .catch(function (error) {
        var previous = store ? store.rollback(key) : null;
        onRollback(previous, error);
        return { ok: false, error: error, previous: previous };
      });
  }

  return {
    BACKOFF_MS: BACKOFF_MS,
    EVENT_KINDS: EVENT_KINDS,
    backoffDelay: backoffDelay,
    createOptimisticStore: createOptimisticStore,
    createStream: createStream,
    runOptimisticAction: runOptimisticAction
  };
});
