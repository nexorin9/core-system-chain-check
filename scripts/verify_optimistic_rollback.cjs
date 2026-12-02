/**
 * 乐观更新失败回滚的**端到端**核验（界面五）。
 *
 * 与 `verify_stream_contract.cjs`（纯逻辑核验）不同，这里对着**真服务**跑：
 *
 *   1. **越权确认被服务端拒绝**——只读岗点「确认」，服务端 403，状态一个
 *      字节都不改；
 *   2. **界面回到服务端真值**——真 stream.js 的乐观更新先画成「已确认」，
 *      请求失败后回滚，乐观补丁清空（界面不再停在自说自话的「已确认」上）；
 *   3. **失败原因交回上层**——页面要能说出「为什么没成」，否则质控员会
 *      再点一次；
 *   4. **回滚后的服务端真值**——仍是「待确认」，界面与服务端对得上。
 *
 * 跑法（可选开发检查，**不进 pytest**——node 是院内网不一定有的东西）::
 *
 *     node scripts/verify_optimistic_rollback.cjs <base_url> '<断点四元组 JSON>'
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

async function main() {
  const baseUrl = process.argv[2];
  const key = JSON.parse(process.argv[3] || "{}");
  if (!baseUrl || !key.visit_no) {
    console.log("用法：node scripts/verify_optimistic_rollback.cjs <base_url> '<json>'");
    process.exit(1);
  }
  const keyId = [key.visit_no, key.rule_code, key.node_kind || "", key.doc_id || ""].join("|");

  /* 只读岗确认：服务端直接 403。 */
  const denied = await fetch(baseUrl + "/api/breaks/confirm", {
    method: "POST",
    headers: {
      "Content-Type": "application/json",
      "X-Auth-User": "view01",
      "X-Auth-Roles": "viewer"
    },
    body: JSON.stringify(key)
  });
  const deniedBody = await denied.json();
  assert(denied.status === 403, "越权确认被服务端拒绝（HTTP 403）");
  assert(
    !!(deniedBody.detail && deniedBody.detail.message),
    "403 带可读原因，页面据此提示"
  );

  /* 真 stream.js 的乐观更新：先画成「已确认」，失败后回滚。 */
  const store = stream.createOptimisticStore();
  let applied = null;
  let rolled = null;
  const outcome = await stream.runOptimisticAction({
    key: keyId,
    target: { state: "confirmed", state_label: "已确认" },
    store: store,
    request: () =>
      fetch(baseUrl + "/api/breaks/confirm", {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          "X-Auth-User": "view01",
          "X-Auth-Roles": "viewer"
        },
        body: JSON.stringify(key)
      })
        .then((response) =>
          response.json().then((payload) => ({
            ok: response.ok,
            status: response.status,
            payload: payload
          }))
        )
        .then((result) => {
          if (!result.ok) {
            const detail = result.payload && result.payload.detail;
            throw new Error(
              "确认失败（HTTP " +
                result.status +
                "）：" +
                ((detail && detail.message) || "服务端没受理")
            );
          }
          return result;
        }),
    onApply: (patch) => {
      applied = patch;
    },
    onRollback: (previous, error) => {
      rolled = { previous: previous, error: error };
    }
  });

  assert(applied !== null && applied.state === "confirmed", "请求发出前界面已乐观改成「已确认」");
  assert(outcome.ok === false, "请求失败，动作结果标为失败");
  assert(store.peek(keyId) === null, "回滚后乐观补丁清空，界面回到服务端真值");
  assert(rolled !== null, "回滚回调被调用");
  assert(
    rolled.error && rolled.error.message.indexOf("确认失败") >= 0,
    "失败原因原样交回上层（页面据此提示）"
  );

  /* 回滚后服务端真值：状态没被这次失败的确认改动。 */
  const query = new URLSearchParams({
    visit_no: key.visit_no,
    rule_code: key.rule_code,
    node_kind: key.node_kind || "",
    doc_id: key.doc_id || ""
  });
  const detailResponse = await fetch(baseUrl + "/api/breaks/detail?" + query.toString());
  const detail = await detailResponse.json();
  assert(detail.state === "detected", "失败的确认没有改动服务端状态（仍是待确认）");
  assert(detail.state_label === "待确认", "服务端真值与界面回滚后的状态一致");

  console.log("\nOPTIMISTIC_ROLLBACK_CHECKS " + checks);
  console.log("OPTIMISTIC_ROLLBACK_FAILURES " + failures);
  if (failures) {
    console.log("OPTIMISTIC_ROLLBACK_RESULT FAIL");
    process.exit(1);
  }
  console.log("OPTIMISTIC_ROLLBACK_RESULT OK");
  process.exit(0);
}

main().catch((error) => {
  console.log("FAIL  " + (error && error.message ? error.message : error));
  console.log("\nOPTIMISTIC_ROLLBACK_CHECKS " + checks);
  console.log("OPTIMISTIC_ROLLBACK_FAILURES " + (failures + 1));
  console.log("OPTIMISTIC_ROLLBACK_RESULT FAIL");
  process.exit(1);
});
