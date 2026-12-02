/**
 * 实时连接与乐观更新的**契约核验**（界面五）。
 *
 * 用真 stream.js（不依赖浏览器、不依赖 npm 包）跑三件事：
 *
 *   1. **断线重连**：连接断了按指数退避自己爬起来，重连时带上游标，
 *      服务端据此补拉断线期间漏掉的那几条；
 *   2. **重连补拉**：服务端回补的事件序号必须大于游标，条数与断线期间
 *      发布的条数一致（不漏、不重）；
 *   3. **乐观更新回滚**：请求失败时界面回到服务端真值，并把失败原因
 *      交回上层提示，绝不停在乐观值上。
 *
 * 跑法（可选开发检查，**不进 pytest**——node 是院内网不一定有的东西）::
 *
 *     node scripts/verify_stream_contract.cjs
 *
 * 退出码 0 = 全部通过；1 = 有断言没过。
 */
const path = require("path");

const stream = require(
  process.env.CSQC_STREAM_JS ||
    path.join(__dirname, "..", "src", "csqc", "web", "static", "stream.js")
);

let failures = 0;
let checks = 0;

function assert(condition, message) {
  checks += 1;
  if (!condition) {
    failures += 1;
    console.log("FAIL  " + message);
  } else {
    console.log("ok    " + message);
  }
}

/** 假 EventSource：记录连接地址，能手动触发事件与断线。 */
function FakeEventSource(url) {
  this.url = url;
  this.listeners = {};
  this.closed = false;
  FakeEventSource.instances.push(this);
}
FakeEventSource.instances = [];
FakeEventSource.prototype.addEventListener = function (kind, handler) {
  this.listeners[kind] = this.listeners[kind] || [];
  this.listeners[kind].push(handler);
};
FakeEventSource.prototype.close = function () {
  this.closed = true;
};
FakeEventSource.prototype.emit = function (kind, payload, lastEventId) {
  const handlers = this.listeners[kind] || [];
  handlers.forEach((handler) => {
    handler({
      data: JSON.stringify(payload === undefined ? {} : payload),
      lastEventId: lastEventId === undefined ? "" : String(lastEventId)
    });
  });
};

/** 假定时器：记下每次调度的延时，由测试自己决定何时触发。 */
function makeTimers() {
  const timers = [];
  return {
    timers: timers,
    setTimeoutImpl: (fn, delay) => {
      timers.push({ fn: fn, delay: delay, fired: false });
      return timers.length;
    },
    clearTimeoutImpl: () => {},
    run: (index) => {
      const timer = timers[index];
      timer.fired = true;
      timer.fn();
    }
  };
}

/* ---------- 1. 断线重连：退避 + 游标 ---------- */

function testReconnect() {
  console.log("\n== 断线重连（指数退避 + 游标）==");
  FakeEventSource.instances = [];
  const clock = makeTimers();
  const statuses = [];
  const events = [];

  const client = stream.createStream({
    url: "/api/stream",
    EventSourceImpl: FakeEventSource,
    setTimeoutImpl: clock.setTimeoutImpl,
    clearTimeoutImpl: clock.clearTimeoutImpl,
    onEvent: (kind, payload, meta) => events.push({ kind: kind, payload: payload, meta: meta }),
    onStatus: (status, detail) => statuses.push({ status: status, detail: detail })
  });

  client.start();
  assert(FakeEventSource.instances.length === 1, "首次连接建了一条 SSE 连接");
  assert(
    FakeEventSource.instances[0].url === "/api/stream",
    "首次连接不带游标（首次连接没有可补的东西）"
  );

  const first = FakeEventSource.instances[0];
  first.onopen();
  assert(
    statuses.some((item) => item.status === "connected"),
    "连上后连接态变成「已连接」"
  );

  /* 服务端推一帧带序号的事件：页面要记住游标。 */
  first.emit("breakpoints", { count: 2 }, 42);
  assert(client.cursor() === 42, "收到带序号的事件后游标推进到 42");

  /* 断线：连接态变「已断开」，并按退避阶梯排下一次重连。 */
  first.onerror();
  assert(
    statuses[statuses.length - 1].status === "disconnected",
    "断线后连接态变成「已断开」"
  );
  assert(clock.timers.length === 1, "断线后排了一次重连");
  assert(clock.timers[0].delay === 1000, "第一次重连等 1 秒（退避阶梯第一档）");

  /* 触发重连：地址要带上游标，服务端才知道从哪儿补起。 */
  clock.run(0);
  assert(FakeEventSource.instances.length === 2, "重连建了第二条连接");
  assert(
    FakeEventSource.instances[1].url === "/api/stream?cursor=42",
    "重连地址带上游标 cursor=42"
  );

  /* 再断一次：退避翻倍。 */
  FakeEventSource.instances[1].onerror();
  assert(clock.timers.length === 2, "第二次断线又排了一次重连");
  assert(clock.timers[1].delay === 2000, "第二次重连等 2 秒（退避阶梯翻倍）");

  /* 服务端把断线期间漏掉的两条补回来：序号必须大于游标。 */
  const resumed = FakeEventSource.instances[1];
  resumed.onopen();
  resumed.emit("breakpoints", { count: 1 }, 43);
  resumed.emit("summary", { visits: 6 }, 44);
  const replayed = events.filter(
    (event) => event.kind === "breakpoints" && parseInt(event.meta.id, 10) > 42
  );
  assert(client.cursor() === 44, "补拉之后游标推进到 44");
  assert(replayed.length === 1, "补拉收到 1 帧断点推送");
  assert(
    parseInt(replayed[0].meta.id, 10) > 42,
    "补拉的事件序号（43）大于断线前的游标（42）"
  );

  client.stop();
  return client;
}

/* ---------- 2. 乐观更新与回滚 ---------- */

async function testOptimisticRollback() {
  console.log("\n== 乐观更新失败回滚 ==");
  const store = stream.createOptimisticStore();
  const key = "123456|R1|preop_discussion|DOC-0001";

  let applied = null;
  let rolled = null;
  const outcome = await stream.runOptimisticAction({
    key: key,
    target: { state: "confirmed", state_label: "已确认" },
    store: store,
    request: () => Promise.reject(new Error("对端没受理（HTTP 500）")),
    onApply: (patch) => {
      applied = patch;
    },
    onRollback: (previous, error) => {
      rolled = { previous: previous, error: error };
    }
  });

  assert(applied !== null && applied.state === "confirmed", "请求发出前界面已乐观改成「已确认」");
  assert(outcome.ok === false, "请求失败，动作结果标为失败");
  assert(store.peek(key) === null, "回滚后存储器里不再有乐观补丁（界面回到服务端真值）");
  assert(rolled !== null, "回滚回调被调用");
  assert(rolled.previous === null, "回滚拿到的是「之前没有补丁」，即服务端原样");
  assert(
    rolled.error && rolled.error.message.indexOf("对端没受理") >= 0,
    "失败原因原样交回上层（页面据此提示）"
  );

  /* 成功这条路：补丁要作废，不能留着把界面钉在乐观值上。 */
  const store2 = stream.createOptimisticStore();
  const ok = await stream.runOptimisticAction({
    key: key,
    target: { state: "confirmed", state_label: "已确认" },
    store: store2,
    request: () => Promise.resolve({ payload: { state: "confirmed" } })
  });
  assert(ok.ok === true, "请求成功，动作结果标为成功");
  assert(store2.peek(key) === null, "成功后乐观补丁作废，接下来由服务端数据接管");

  /* 连续两次操作：回滚要回到「上一次的补丁」，而不是原始值。 */
  const store3 = stream.createOptimisticStore();
  store3.apply(key, { state: "confirmed", state_label: "已确认" });
  const token = store3.apply(key, { state: "issued", state_label: "已开单" });
  assert(token.previous.state === "confirmed", "第二次乐观更新记住了第一次的值");
  assert(
    store3.rollback(key).state === "confirmed",
    "回滚回到上一次的值，而不是直接回到服务端原样"
  );
}

/* ---------- 3. 退避阶梯 ---------- */

function testBackoff() {
  console.log("\n== 退避阶梯 ==");
  const steps = [1000, 2000, 4000, 8000, 16000, 30000];
  assert(stream.backoffDelay(0, steps) === 1000, "第 1 次断线等 1 秒");
  assert(stream.backoffDelay(1, steps) === 2000, "第 2 次断线等 2 秒");
  assert(stream.backoffDelay(5, steps) === 30000, "第 6 次断线等 30 秒（封顶）");
  assert(stream.backoffDelay(9, steps) === 30000, "再往后仍是 30 秒（封顶不越界）");
}

/* ---------- 跑起来 ---------- */

(async function main() {
  testReconnect();
  await testOptimisticRollback();
  testBackoff();
  console.log("\nSTREAM_CONTRACT_CHECKS " + checks);
  console.log("STREAM_CONTRACT_FAILURES " + failures);
  if (failures) {
    console.log("STREAM_CONTRACT_RESULT FAIL");
    process.exit(1);
  }
  console.log("STREAM_CONTRACT_RESULT OK");
  process.exit(0);
})();
