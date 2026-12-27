// Run only against decision_ui_server.py. The identity guard prevents any
// test decision from being written to the user's working database.
import assert from "node:assert/strict";
import {spawn} from "node:child_process";
import {mkdtemp, mkdir, writeFile} from "node:fs/promises";
import {tmpdir} from "node:os";
import path from "node:path";

const origin = "http://127.0.0.1:5059";
const identity = await (await fetch(origin + "/_test/identity")).json();
assert.deepEqual(identity, {database: "temporary", fixture: "decision-ui-only"});
const browserPath = process.env.TEST_BROWSER || "C:/Program Files/Google/Chrome/Application/chrome.exe";
const profile = await mkdtemp(path.join(tmpdir(), "return-decisions-ui-"));
const browser = spawn(browserPath, ["--headless=new", "--remote-debugging-port=9225",
  "--remote-debugging-address=127.0.0.1", `--user-data-dir=${profile}`,
  "--no-first-run", "--no-default-browser-check", "--disable-background-networking", "--disable-sync", "about:blank"],
{windowsHide: true, stdio: "ignore"});
const pause = ms => new Promise(resolve => setTimeout(resolve, ms));
let socket;
try {
  let targets;
  for (let i = 0; i < 100; i++) {
    try { targets = await (await fetch("http://127.0.0.1:9225/json/list")).json(); break; }
    catch { await pause(100); }
  }
  assert.ok(targets, "Browser failed to start");
  socket = new WebSocket(targets.find(target => target.type === "page").webSocketDebuggerUrl);
  await new Promise(resolve => socket.addEventListener("open", resolve, {once: true}));
  let nextId = 0;
  const pending = new Map();
  const exceptions = [];
  const postBodies = [];
  socket.addEventListener("message", ({data}) => {
    const result = JSON.parse(data);
    if (result.method === "Runtime.exceptionThrown") exceptions.push(result.params);
    if (result.method === "Network.requestWillBeSent" && result.params.request.method === "POST" &&
        result.params.request.url.endsWith("/decision")) postBodies.push(JSON.parse(result.params.request.postData));
    if (!result.id || !pending.has(result.id)) return;
    const entry = pending.get(result.id);
    pending.delete(result.id);
    if (result.error) entry.reject(new Error(JSON.stringify(result.error)));
    else entry.resolve(result.result);
  });
  function send(method, params = {}) {
    const id = ++nextId;
    return new Promise((resolve, reject) => {
      pending.set(id, {resolve, reject});
      socket.send(JSON.stringify({id, method, params}));
    });
  }
  async function evaluate(expression) {
    const result = await send("Runtime.evaluate", {expression, awaitPromise: true, returnByValue: true});
    if (result.exceptionDetails) throw new Error(JSON.stringify(result.exceptionDetails));
    return result.result.value;
  }
  async function waitFor(expression) {
    const start = Date.now();
    while (Date.now() - start < 15000) {
      if (await evaluate(expression)) return;
      await pause(80);
    }
    throw new Error("Timeout: " + expression);
  }
  async function reset(mode = "default") {
    const response = await fetch(origin + "/_test/reset", {method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify({mode})});
    assert.equal(response.status, 200);
    await send("Page.navigate", {url: "about:blank"});
    await waitFor("location.href === 'about:blank'");
    await send("Page.navigate", {url: origin});
    await waitFor("document.querySelector('#selected-case-id')?.textContent === 'RC-6001'");
  }
  async function choose(id) {
    await evaluate(`document.querySelector('[data-case-id="${id}"]').click()`);
    await waitFor(`document.querySelector('#selected-case-id')?.textContent === '${id}'`);
  }
  async function fill({decision, reason = "TEST_REASON", historyReason, lines} = {}) {
    if (decision) await evaluate(`{const select=document.querySelector('#decision-choice'); select.value=${JSON.stringify(decision)}; select.dispatchEvent(new Event('change'));}`);
    await evaluate(`{const input=document.querySelector('#decision-reason-code'); input.value=${JSON.stringify(historyReason || reason)}; input.dispatchEvent(new Event('input'));
      const summary=document.querySelector('#decision-summary'); summary.value='Менеджер проверил источники и подтвердил основания.'; summary.dispatchEvent(new Event('input'));}`);
    if (lines) await evaluate(`for(const input of document.querySelectorAll('.decision-products input')){input.checked=${JSON.stringify(lines)}.includes(input.value); input.dispatchEvent(new Event('change'));}`);
    await evaluate(`{const input=document.querySelector('#decision-confirmed'); if(!input.closest('label').hidden){input.checked=true;input.dispatchEvent(new Event('change'));}}`);
  }
  async function submit() { await evaluate("document.querySelector('#save-decision').click()"); }
  async function cardData(id) { return (await (await fetch(origin + "/api/cases/" + id)).json()); }
  async function saved(id, expected) {
    await waitFor("document.querySelector('.decision-saved') !== null");
    const data = await cardData(id);
    assert.equal(data.case.status, expected);
    assert.equal(await evaluate("document.querySelector('.card-heading .badge').textContent"),
      await evaluate(`statusText(${JSON.stringify(expected)})`));
    assert.equal(await evaluate(`document.querySelector('[data-case-id="${id}"] .queue-status').textContent`),
      await evaluate(`statusLabels[${JSON.stringify(expected)}]`));
    assert.equal(await evaluate("document.querySelector('#save-decision') === null"), true);
    assert.equal(await evaluate("document.querySelector('#analyze-button').disabled"), true);
    return data;
  }
  await send("Page.enable");
  await send("Runtime.enable");
  await send("Network.enable");
  await send("Network.setCacheDisabled", {cacheDisabled: true});
  await send("Emulation.setDeviceMetricsOverride", {width: 1440, height: 1100, deviceScaleFactor: 1, mobile: false});

  await reset();
  assert.equal(await evaluate("document.querySelector('#decision-manager, #decision-reason-choice, #decision-new-reason') === null"), true);
  assert.equal(await evaluate("document.querySelector('#decision-reason-code').tagName"), "INPUT");
  assert.equal(await evaluate("document.querySelectorAll('.decision-form select').length"), 1);
  await fill();
  const count = postBodies.length;
  await evaluate("{const input=document.querySelector('#decision-reason-code');input.value='ПРИЧИНА';input.dispatchEvent(new Event('input'));}");
  await submit();
  await pause(120);
  assert.equal(postBodies.length, count);
  await fill();
  await evaluate("document.querySelector('#decision-confirmed').checked=false");
  await submit();
  await pause(120);
  assert.equal(postBodies.length, count);
  await evaluate("document.querySelector('#decision-confirmed').checked=true; document.querySelector('#decision-confirmed').dispatchEvent(new Event('change'))");
  await submit();
  const approved = await saved("RC-6001", "RETURN_AUTHORIZED");
  assert.equal(approved.manager_decision.reason_code, "TEST_REASON");
  assert.equal(approved.manager_decision.summary, postBodies.at(-1).summary);
  assert.equal(approved.return_history.find(row => row.case_id === "RC-6001").summary, postBodies.at(-1).summary);
  assert.equal("manager_name" in approved.manager_decision, false);
  assert.ok(approved.manager_decision.authorization_reference);
  assert.ok(await evaluate("document.querySelector('#authorization-reference').textContent"));
  await choose("RC-6002");
  await choose("RC-6001");
  assert.ok((await cardData("RC-6001")).manager_decision.authorization_reference);
  await send("Page.reload", {ignoreCache: true});
  await waitFor("document.querySelector('.decision-saved') !== null");
  console.log("Explicit approval, checkbox, authorization, status, queue, history and reload: OK");

  await reset();
  await fill({decision: "RETURN_DENIED"});
  assert.equal(await evaluate("document.querySelector('#save-decision').textContent"), "Сохранить изменённое решение");
  await submit();
  const denied = await saved("RC-6001", "RETURN_DENIED");
  assert.equal(denied.agent_result.route, "RECOMMEND_APPROVE");
  assert.equal(denied.manager_decision.authorization_reference, null);
  console.log("Manager overrides recommendation; agent result unchanged; denial has no authorization: OK");

  for (const decision of ["AWAITING_INFORMATION", "MANUAL_REVIEW"]) {
    await reset();
    await fill({decision});
    await submit();
    assert.equal((await saved("RC-6001", decision)).manager_decision.authorization_reference, null);
  }
  await reset("duplicate");
  await choose("RC-6005");
  await fill({decision: "RETURN_AUTHORIZED", historyReason: "ITEM_DOES_NOT_WORK"});
  await submit();
  await waitFor("document.querySelector('#decision-panel [role=alert]') !== null");
  assert.ok((await evaluate("document.querySelector('#decision-panel [role=alert]').textContent")).includes("DUPLICATE_AUTHORIZATION"));
  assert.equal((await cardData("RC-6005")).manager_decision, null);
  await fill({decision: "CLOSED_AS_DUPLICATE", historyReason: "ITEM_DOES_NOT_WORK"});
  await submit();
  assert.equal((await saved("RC-6005", "CLOSED_AS_DUPLICATE")).manager_decision.authorization_reference, null);
  console.log("Information, manual and duplicate outcomes; duplicate approval blocked: OK");

  await reset();
  await choose("RC-6016");
  await fill({decision: "RETURN_AUTHORIZED", lines: ["1", "2"]});
  await submit();
  const multiple = await saved("RC-6016", "RETURN_AUTHORIZED");
  assert.deepEqual(multiple.manager_decision.item_line_ids, ["1", "2"]);
  assert.equal(multiple.return_history.filter(row => row.case_id === "RC-6016").length, 1);
  assert.deepEqual(multiple.return_history.find(row => row.case_id === "RC-6016").item_line_ids, ["1", "2"]);
  assert.equal(await evaluate("Array.from(document.querySelectorAll('.history-entry .fields div')).find(node=>node.querySelector('dt').textContent==='Товарные позиции').querySelector('dd').textContent"), "1, 2");
  console.log("Two selected items share one authorization: OK");

  await reset();
  await fill();
  await fetch(origin + "/_test/new-analysis/RC-6001", {method: "POST"});
  await submit();
  await waitFor("document.querySelector('#decision-panel [role=alert]') !== null");
  assert.ok((await evaluate("document.querySelector('#decision-panel [role=alert]').textContent")).includes("ANALYSIS_STALE"));
  assert.equal((await cardData("RC-6001")).manager_decision, null);
  console.log("Stale analysis cannot be confirmed: OK");

  await reset();
  await fill();
  await evaluate(`const realFetch=window.fetch; window.fetch=async(url,options)=>{const response=await realFetch(url,options);
    if(String(url).endsWith('/decision'))await new Promise(resolve=>{window.releaseDecision=resolve;}); return response;};`);
  const beforePosts = postBodies.length;
  await submit();
  await waitFor("typeof window.releaseDecision === 'function'");
  assert.equal(await evaluate("document.querySelector('#save-decision').matches(':disabled')"), true);
  await submit();
  assert.equal(postBodies.length, beforePosts + 1);
  await choose("RC-6002");
  await evaluate("window.releaseDecision()");
  await pause(200);
  assert.equal(await evaluate("document.querySelector('#selected-case-id').textContent"), "RC-6002");
  await choose("RC-6001");
  await saved("RC-6001", "RETURN_AUTHORIZED");
  console.log("Duplicate click blocked; response cannot replace another selected case: OK");

  await evaluate("document.querySelector('#decision-panel').scrollIntoView()");
  await mkdir(".tools", {recursive: true});
  const screenshot = await send("Page.captureScreenshot", {format: "png", captureBeyondViewport: false});
  await writeFile(".tools/step6-decision.png", Buffer.from(screenshot.data, "base64"));
  await send("Emulation.setDeviceMetricsOverride", {width: 390, height: 844, deviceScaleFactor: 1, mobile: true});
  assert.equal(await evaluate("document.documentElement.scrollWidth > innerWidth"), false);
  assert.deepEqual(exceptions, []);
  console.log("Mobile 390px and no unhandled JavaScript exceptions: OK");
  await send("Browser.close");
  socket.close();
} finally {
  if (socket?.readyState === WebSocket.OPEN) {
    socket.send(JSON.stringify({id: 999999, method: "Browser.close"}));
    socket.close();
  }
  browser.unref();
}
