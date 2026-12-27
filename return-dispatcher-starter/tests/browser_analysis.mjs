// Browser integration checks. Default mode intercepts model responses in the
// isolated test browser and never sends POST requests to the real agent.
// --live performs exactly one real analysis through the UI instead.
// --saved checks the existing real result through read-only requests.
import assert from "node:assert/strict";
import {spawn} from "node:child_process";
import {existsSync} from "node:fs";
import {mkdtemp, mkdir, writeFile} from "node:fs/promises";
import {tmpdir} from "node:os";
import path from "node:path";

const argument = name => process.argv.find(value => value.startsWith(`--${name}=`))?.split("=").slice(1).join("=");
const origin = (argument("origin") || "http://127.0.0.1:5000").replace(/\/$/, "");
const live = process.argv.includes("--live");
const savedOnly = process.argv.includes("--saved");
const debugPort = Number(argument("debug-port") || 9224);
const browserPath = argument("browser") || [
  "C:/Program Files/Google/Chrome/Application/chrome.exe",
  "C:/Program Files (x86)/Microsoft/Edge/Application/msedge.exe",
].find(existsSync);
assert.ok(browserPath, "Pass --browser=<path to Chrome or Edge>");
await (await fetch(origin + "/api/cases", {signal: AbortSignal.timeout(5000)})).json();
const profile = await mkdtemp(path.join(tmpdir(), "return-dispatcher-ui-"));
const browser = spawn(browserPath, ["--headless=new", `--remote-debugging-port=${debugPort}`,
  "--remote-debugging-address=127.0.0.1", `--user-data-dir=${profile}`,
  "--no-first-run", "--no-default-browser-check", "--disable-background-networking", "--disable-sync", "about:blank"],
{windowsHide: true, stdio: "ignore"});
let socket;
const pause = ms => new Promise(resolve => setTimeout(resolve, ms));
try {
  let targets;
  for (let attempt = 0; attempt < 100; attempt++) {
    try { targets = await (await fetch(`http://127.0.0.1:${debugPort}/json/list`)).json(); break; }
    catch { await pause(100); }
  }
  assert.ok(targets, "Test browser failed to start");
  socket = new WebSocket(targets.find(target => target.type === "page").webSocketDebuggerUrl);
  await new Promise((resolve, reject) => {
    socket.addEventListener("open", resolve, {once: true});
    socket.addEventListener("error", reject, {once: true});
  });
  let nextId = 0;
  const pending = new Map();
  const exceptions = [];
  const interceptionErrors = [];
  const saved = new Map();
  let mode = "success";
  let chosenRoute = "NEED_MORE_INFORMATION";
  let postCount = 0;
  let version = 10000;
  let heldPost;
  let heldCard;
  let holdCard = false;
  let closedCase = false;

  function send(method, params = {}) {
    const id = ++nextId;
    return new Promise((resolve, reject) => {
      pending.set(id, {resolve, reject});
      socket.send(JSON.stringify({id, method, params}));
    });
  }
  function fixture(caseId) {
    return {
      id: ++version, created_at: "2026-12-27T12:34:56.000Z", case_id: caseId,
      route: chosenRoute, rationale: "Тестовое обоснование для проверки интерфейса.",
      facts: [{text: "Тестовый факт.", sources: ["/case/letter", "/order/items/0/name"]}],
      applied_rules: [{rule_id: "P-2", explanation: "Тестовое применение правила."}],
      missing_information: chosenRoute === "NEED_MORE_INFORMATION" ? ["Тестовое сведение"] : [],
      questions: chosenRoute === "NEED_MORE_INFORMATION" ? ["Тестовый вопрос?"] : [],
      uncertainties: chosenRoute === "MANUAL_REVIEW" ? ["Тестовая неопределённость"] : [],
      escalation_reason: chosenRoute === "MANUAL_REVIEW" ? "Тестовая причина передачи." : null,
      related_history: chosenRoute === "DUPLICATE_OR_PROCESSED" ? [{record_id: "TEST-HISTORY", explanation: "Тестовое сопоставление."}] : [],
      customer_draft_md: "# Клиент\n\nТестовый клиентский черновик.",
      manager_draft_md: "# Менеджер\n\nТестовый внутренний черновик.",
    };
  }
  async function fulfill(requestId, data, status = 200, type = "application/json") {
    const body = typeof data === "string" ? data : JSON.stringify(data);
    await send("Fetch.fulfillRequest", {requestId, responseCode: status,
      responseHeaders: [{name: "Content-Type", value: type + "; charset=utf-8"}],
      body: Buffer.from(body).toString("base64")});
  }
  async function intercept(event) {
    const {requestId, request} = event;
    const url = new URL(request.url);
    const match = /^\/api\/cases\/([^/]+)(\/analyze)?$/.exec(url.pathname);
    if (!match) return send("Fetch.continueRequest", {requestId});
    const caseId = decodeURIComponent(match[1]);
    if (request.method === "POST") {
      postCount++;
      if (mode === "hold") { heldPost = {requestId, caseId}; return; }
      await pause(120);
      if (mode === "error") return fulfill(requestId, {error: {code: "OUTPUT_SCHEMA_INVALID", message: "Тестовая ошибка проверки."}}, 422);
      if (mode === "network") return send("Fetch.failRequest", {requestId, errorReason: "ConnectionClosed"});
      if (mode === "html") return fulfill(requestId, "<html>Test upstream error</html>", 502, "text/html");
      const result = fixture(caseId);
      if (mode === "incomplete") { delete result.facts; return fulfill(requestId, {analysis: result}); }
      if (mode === "wrong-case") return fulfill(requestId, {analysis: {...result, case_id: "OTHER"}});
      if (mode === "mixed") return fulfill(requestId, {analysis: {...result, error: {code: "ANALYSIS_FAILED", message: "Test"}}});
      if (mode === "xss") {
        result.rationale = '<img src=x onerror="window.__xss=true">';
        result.facts[0].text = "<script>window.__xss=true</script>";
        result.applied_rules[0].explanation = '<svg onload="window.__xss=true"></svg>';
        result.customer_draft_md = "# Test\n<script>window.__xss=true</script>";
        result.manager_draft_md = '<iframe src="javascript:alert(1)"></iframe>';
      }
      saved.set(caseId, result);
      return fulfill(requestId, {analysis: result});
    }
    const response = await fetch(request.url);
    const data = await response.json();
    if (saved.has(caseId)) data.agent_result = saved.get(caseId);
    if (closedCase && caseId === "RC-6001") data.case.status = "RETURN_DENIED";
    if (holdCard && caseId === "RC-6001") { heldCard = {requestId, data}; return; }
    return fulfill(requestId, data, response.status);
  }
  socket.addEventListener("message", ({data}) => {
    const result = JSON.parse(data);
    if (result.method === "Runtime.exceptionThrown") exceptions.push(result.params);
    if (result.method === "Fetch.requestPaused") intercept(result.params).catch(error => interceptionErrors.push(error.message));
    if (!result.id) return;
    const entry = pending.get(result.id);
    if (!entry) return;
    pending.delete(result.id);
    if (result.error) entry.reject(new Error(JSON.stringify(result.error)));
    else entry.resolve(result.result);
  });
  async function evaluate(expression) {
    const result = await send("Runtime.evaluate", {expression, returnByValue: true, awaitPromise: true});
    if (result.exceptionDetails) throw new Error(JSON.stringify(result.exceptionDetails));
    return result.result.value;
  }
  async function waitFor(expression, timeout = 10000) {
    const start = Date.now();
    while (Date.now() - start < timeout) {
      if (typeof expression === "function" ? await expression() : await evaluate(expression)) return;
      await pause(80);
    }
    throw new Error("Timeout: " + expression);
  }
  async function choose(caseId) {
    await evaluate(`document.querySelector('[data-case-id="${caseId}"]').click()`);
    await waitFor(`document.querySelector('#selected-case-id')?.textContent === '${caseId}'`);
  }
  async function start() { await evaluate("document.querySelector('#analyze-button').click()"); }
  async function expectResult(result) {
    await waitFor(`document.querySelector('.analysis-result')?.dataset.analysisId === '${result.id}'`);
    assert.equal(await evaluate("document.querySelector('.analysis-route').dataset.route"), result.route);
    assert.equal(await evaluate("document.querySelector('.analysis-rationale').textContent"), result.rationale);
    assert.equal(await evaluate("document.querySelector('#customer-draft').textContent"), result.customer_draft_md);
    assert.equal(await evaluate("document.querySelector('#manager-draft').textContent"), result.manager_draft_md);
    assert.deepEqual(await evaluate("Array.from(document.querySelectorAll('.fact-text'), n => n.textContent)"), result.facts.map(f => f.text));
    assert.deepEqual(await evaluate("Array.from(document.querySelectorAll('.fact-sources code'), n => n.textContent)"), result.facts.flatMap(f => f.sources));
    assert.deepEqual(await evaluate("Array.from(document.querySelectorAll('.analysis-rules strong'), n => n.textContent)"), result.applied_rules.map(r => r.rule_id));
    assert.deepEqual(await evaluate("Array.from(document.querySelectorAll('.analysis-rules p'), n => n.textContent)"), result.applied_rules.map(r => r.explanation));
  }

  await send("Page.enable");
  await send("Runtime.enable");
  await send("Network.enable");
  await send("Network.setCacheDisabled", {cacheDisabled: true});
  if (!live && !savedOnly) await send("Fetch.enable", {patterns: [{urlPattern: origin + "/api/cases/*", requestStage: "Request"}]});
  await send("Emulation.setDeviceMetricsOverride", {width: 1440, height: 1100, deviceScaleFactor: 1, mobile: false});
  await send("Page.navigate", {url: origin});
  await waitFor("document.querySelector('#analyze-button') !== null");

  if (live || savedOnly) {
    await choose("RC-6003");
    const before = (await (await fetch(origin + "/api/cases/RC-6003/analyses")).json()).analyses;
    const oldId = before[0]?.id ?? 0;
    if (live) {
      console.log("Starting one live Yandex analysis through the UI…");
      await start();
      assert.equal(await evaluate("document.querySelector('#analyze-button').disabled"), true);
      await waitFor("!document.querySelector('#analyze-button').disabled", 240000);
    }
    assert.equal(await evaluate("document.querySelector('.analysis-error')?.textContent ?? ''"), "");
    const result = (await (await fetch(origin + "/api/cases/RC-6003")).json()).agent_result;
    assert.ok(live ? result.id > oldId : result.id === oldId);
    await expectResult(result);
    await choose("RC-6001");
    await choose("RC-6003");
    await expectResult(result);
    await send("Page.reload", {ignoreCache: true});
    await waitFor("document.querySelector('#analyze-button') !== null");
    await choose("RC-6003");
    await expectResult(result);
    console.log("Real saved result matches SQLite-backed API after selection and reload:", result.id, result.route);
  } else {
    for (const route of ["RECOMMEND_APPROVE", "RECOMMEND_DENY", "NEED_MORE_INFORMATION", "MANUAL_REVIEW", "DUPLICATE_OR_PROCESSED"]) {
      chosenRoute = route;
      await start();
      await waitFor(() => saved.get("RC-6001")?.route === route);
      await expectResult(saved.get("RC-6001"));
      const text = await evaluate("document.querySelector('#analysis-panel').textContent");
      for (const value of [...saved.get("RC-6001").missing_information, ...saved.get("RC-6001").questions,
        ...saved.get("RC-6001").uncertainties, ...saved.get("RC-6001").related_history.map(row => row.record_id)]) assert.ok(text.includes(value));
    }
    console.log("All five routes, facts, sources, rules, conditional fields and separate drafts: OK");

    const prior = saved.get("RC-6001");
    for (const failure of ["error", "network", "html", "wrong-case", "mixed", "incomplete"]) {
      mode = failure;
      await start();
      await waitFor("document.querySelector('.analysis-error') !== null");
      await expectResult(prior);
      assert.equal(await evaluate("document.querySelector('#analyze-button').disabled"), false);
    }
    console.log("Schema, network, non-JSON, mismatched and mixed replies preserve previous result: OK");

    mode = "hold";
    const count = postCount;
    await start();
    await waitFor(() => heldPost !== undefined);
    await start();
    assert.equal(postCount, count + 1);
    assert.equal(await evaluate("document.querySelector('#analyze-button').disabled"), true);
    await choose("RC-6002");
    const newResult = fixture("RC-6001");
    saved.set("RC-6001", newResult);
    await fulfill(heldPost.requestId, {analysis: newResult});
    heldPost = undefined;
    await pause(150);
    assert.equal(await evaluate("document.querySelector('#selected-case-id').textContent"), "RC-6002");
    await choose("RC-6001");
    await expectResult(newResult);
    console.log("Pending duplicate clicks blocked; completion cannot overwrite another case: OK");

    await start();
    await waitFor(() => heldPost !== undefined);
    await choose("RC-6002");
    holdCard = true;
    await evaluate("document.querySelector('[data-case-id=RC-6001]').click()");
    await waitFor(() => heldCard !== undefined);
    const newest = fixture("RC-6001");
    saved.set("RC-6001", newest);
    await fulfill(heldPost.requestId, {analysis: newest});
    heldPost = undefined;
    await pause(150);
    await fulfill(heldCard.requestId, heldCard.data);
    heldCard = undefined;
    holdCard = false;
    await expectResult(newest);
    console.log("Older GET arriving after completed POST cannot overwrite new result: OK");

    mode = "xss";
    await start();
    await waitFor(() => saved.get("RC-6001").id > newest.id);
    await expectResult(saved.get("RC-6001"));
    assert.equal(await evaluate("!window.__xss && document.querySelectorAll('.analysis-result img, .analysis-result script, .analysis-result svg, .analysis-result iframe').length === 0"), true);
    console.log("Model HTML in facts, rationale, rules and drafts is never executed: OK");

    closedCase = true;
    await choose("RC-6002");
    await choose("RC-6001");
    assert.equal(await evaluate("document.querySelector('#analyze-button').disabled"), true);
    closedCase = false;
    await choose("RC-6002");
    await choose("RC-6001");
    mode = "success";
    chosenRoute = "NEED_MORE_INFORMATION";
    await start();
    await waitFor(() => saved.get("RC-6001").id > newest.id + 1);
    await expectResult(saved.get("RC-6001"));
    await send("Page.reload", {ignoreCache: true});
    await waitFor("document.querySelector('.analysis-result') !== null");
    await expectResult(saved.get("RC-6001"));
    console.log("Closed case button disabled; saved result survives browser reload: OK");
  }
  await evaluate("document.querySelector('#analysis-panel').scrollIntoView()");
  await mkdir(".tools", {recursive: true});
  const screenshot = await send("Page.captureScreenshot", {format: "png", captureBeyondViewport: false});
  await writeFile(`.tools/step5-${live ? "live" : "test"}.png`, Buffer.from(screenshot.data, "base64"));
  await send("Emulation.setDeviceMetricsOverride", {width: 390, height: 844, deviceScaleFactor: 1, mobile: true});
  assert.equal(await evaluate("document.documentElement.scrollWidth > window.innerWidth"), false);
  assert.deepEqual(exceptions, []);
  assert.deepEqual(interceptionErrors, []);
  console.log("Mobile 390px: no horizontal overflow; no unhandled JavaScript errors");
  await send("Browser.close");
  socket.close();
} finally {
  if (socket?.readyState === WebSocket.OPEN) {
    socket.send(JSON.stringify({id: 999999, method: "Browser.close"}));
    socket.close();
  }
  browser.unref();
}
