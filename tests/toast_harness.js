const fs = require("fs");
const html = fs.readFileSync(process.argv[2], "utf8");
function grab(name) {
  let i = html.indexOf("function " + name + "(");
  if (i < 0) throw new Error("missing " + name);
  if (html.slice(Math.max(0, i - 6), i) === "async ") i -= 6;
  let depth = 0, started = false;
  for (let j = i; j < html.length; j++) {
    const c = html[j];
    if (c === "{") { depth++; started = true; }
    else if (c === "}") { depth--; if (started && depth === 0) return html.slice(i, j + 1); }
  }
  throw new Error("unbalanced " + name);
}
const el = (id) => {
  const listeners = {};
  return {
    id, style: {}, hidden: true, className: "", textContent: "", onclick: null, children: [],
    addEventListener: (type, fn) => { listeners[type] = fn; },
    dispatch: (type) => { if (listeners[type]) listeners[type](); },
    appendChild: () => {}, remove: () => {}, select: () => {}, scrollIntoView: () => {},
  };
};
const nodes = {};
["result","resultText","resultClose","report","reportTitle","reportBody","reportClose","reportCopy","reportFine"]
  .forEach((k) => { nodes[k] = el(k); });
global.document = {
  getElementById: (id) => nodes[id] || el(id),
  createElement: () => el("tmp"),
  createRange: () => ({ selectNodeContents: () => {} }),
  execCommand: () => { global.__execCalled = (global.__execCalled || 0) + 1; return global.__execResult; },
  addEventListener: () => {},
  body: { appendChild: () => {} },
};
global.window = { getSelection: () => ({ removeAllRanges: () => {}, addRange: () => {} }) };
const timers = [];
global.setTimeout = (fn, ms) => { timers.push(ms); return timers.length; };
global.clearTimeout = () => { global.__cleared = (global.__cleared || 0) + 1; };
const src = [grab("hideToast"), grab("showToast"), grab("hideReport"), grab("showReport"), grab("show"), grab("bindToastAndReport")].join("\n");
const fn = new Function("result", "toastTimer", "navigator", "nodes", src + String.fromCharCode(10) + "bindToastAndReport();" + String.fromCharCode(10) + "return { show: show };");

(async () => {
  const out = {};
  // 1) 关闭按钮真的绑上了吗
  Object.defineProperty(globalThis, "navigator", { configurable: true, value: { clipboard: { writeText: async () => { global.__clip = true; } } } });
  const api = fn(nodes.result, null, global.navigator, nodes);
  api.show("已保存");
  nodes.resultClose.onclick();
  out.toastClosed = nodes.result.style.display;
  api.show("多行\n第二行");
  nodes.reportClose.onclick();
  out.reportClosed = nodes.report.hidden;

  // 2) 复制：优先 clipboard
  const api2 = fn(nodes.result, null, global.navigator, nodes);
  nodes.report.hidden = false;
  nodes.reportBody.textContent = "报告正文";
  await nodes.reportCopy.onclick();
  out.clipUsed = !!global.__clip;

  // 3) 复制：没有 clipboard 时走 execCommand
  global.__execCalled = 0; global.__execResult = true;
  const api3 = fn(nodes.result, null, {});
  await nodes.reportCopy.onclick();
  out.execCalled = global.__execCalled;

  // 4) 复制：两者都不可用 -> 提示手动选中，不抛异常
  global.__execResult = false;
  let errored = false;
  try { await nodes.reportCopy.onclick(); } catch (e) { errored = true; }
  out.copyFallbackError = errored;
  out.fallbackToast = nodes.resultText.textContent;

  // 5) 悬停暂停 / 移出重启
  const api4 = fn(nodes.result, null, global.navigator, nodes);
  api4.show("暂停测试");
  global.__cleared = 0;
  nodes.result.dispatch("mouseenter");
  out.pausedClearedTimer = global.__cleared >= 1;
  nodes.result.dispatch("mouseleave");
  out.resumedTimers = timers.slice(-1);

  // 6) 短提示不得清掉正在看的报告
  const api5 = fn(nodes.result, null, global.navigator, nodes);
  api5.show("报告\n第二行");
  api5.show("已保存");
  out.reportAfterToast = nodes.report.hidden;

  console.log(JSON.stringify(out));
})();