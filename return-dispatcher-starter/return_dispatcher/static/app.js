"use strict";

const list = document.querySelector("#case-list");
const card = document.querySelector("#case-card");
const queueMessage = document.querySelector("#queue-message");
const statusLabels = {
  OPEN: "Открыто",
  DELIVERED: "Доставлен",
  RETURN_AUTHORIZED: "Разрешение выдано",
  INFORMATION_PROVIDED: "Информация предоставлена",
  RETURN_DENIED: "Отказано",
  AWAITING_INFORMATION: "Ожидает уточнений",
  MANUAL_REVIEW: "Ручное рассмотрение",
  CLOSED_AS_DUPLICATE: "Закрыто как повторное",
};
const categoryLabels = {
  APPAREL: "Одежда",
  PERSONAL_ELECTRONICS: "Персональная электроника",
  HOME_GOODS: "Товары для дома",
  HIGH_VALUE_ELECTRONICS: "Дорогая электроника",
  KITCHEN_APPLIANCES: "Кухонная техника",
  WEARABLE_ELECTRONICS: "Носимая электроника",
};
const money = new Intl.NumberFormat("ru-RU", {style: "currency", currency: "RUB"});
const routeLabels = {
  RECOMMEND_APPROVE: "Рекомендация одобрить возврат",
  RECOMMEND_DENY: "Рекомендация отказать",
  NEED_MORE_INFORMATION: "Нужно уточнить сведения",
  MANUAL_REVIEW: "Ручное рассмотрение",
  DUPLICATE_OR_PROCESSED: "Повторное или обработанное обращение",
};
// Transient request state only. Persisted results are always loaded from the API.
const analysisRequests = new Map();
const decisionStates = new Map();
const routeDecisions = {
  RECOMMEND_APPROVE: "RETURN_AUTHORIZED", RECOMMEND_DENY: "RETURN_DENIED",
  NEED_MORE_INFORMATION: "AWAITING_INFORMATION", MANUAL_REVIEW: "MANUAL_REVIEW",
  DUPLICATE_OR_PROCESSED: "CLOSED_AS_DUPLICATE",
};
const decisionLabels = {
  RETURN_AUTHORIZED: "Одобрить возврат", RETURN_DENIED: "Отказать",
  AWAITING_INFORMATION: "Запросить сведения", MANUAL_REVIEW: "Передать на ручное рассмотрение",
  CLOSED_AS_DUPLICATE: "Закрыть как повторное",
};
let cardRequest;
let selectedCaseId;
let currentCardData;

// All customer and database text is inserted as text, never interpreted as HTML.
function element(tag, text, className) {
  const node = document.createElement(tag);
  if (text !== undefined) node.textContent = text;
  if (className) node.className = className;
  return node;
}

function dateText(value) {
  if (!value) return "Не указано";
  const match = /^(\d{4})-(\d{2})-(\d{2})(?:T(\d{2}:\d{2}):\d{2}(?:\.\d+)?(Z|[+-]\d{2}:\d{2}))?$/.exec(value);
  if (!match) return value;
  const date = `${match[3]}.${match[2]}.${match[1]}`;
  return match[4] ? `${date}, ${match[4]} (${match[5]})` : date;
}

function statusText(status) {
  return statusLabels[status] ? `${statusLabels[status]} · ${status}` : status;
}

function fields(entries) {
  const dl = element("dl", undefined, "fields");
  for (const [label, value] of entries) {
    const group = element("div");
    group.append(element("dt", label), element("dd", value ?? "Не указано"));
    dl.append(group);
  }
  return dl;
}

function section(title) {
  const node = element("section", undefined, "detail-section");
  node.append(element("h3", title));
  return node;
}

class APIError extends Error {
  constructor(code, message) {
    super(message);
    this.code = code;
  }
}

async function fetchJSON(url, signal, options = {}) {
  let response;
  try {
    response = await fetch(url, {...options, signal, headers: {Accept: "application/json", ...options.headers}});
  } catch (error) {
    if (signal?.aborted) throw error;
    throw new APIError("NETWORK_ERROR", "Нет соединения с сервером. Проверьте, что Flask запущен.");
  }
  let data;
  try {
    data = await response.json();
  } catch {
    throw new APIError("RESPONSE_INVALID", "Сервер вернул ответ, который не удалось прочитать.");
  }
  if (!data || typeof data !== "object" || Array.isArray(data)) {
    throw new APIError("RESPONSE_INVALID", "Сервер вернул ответ в неизвестном формате.");
  }
  if (!response.ok) {
    throw new APIError(
      typeof data.error?.code === "string" ? data.error.code : `HTTP_${response.status}`,
      typeof data.error?.message === "string" ? data.error.message : "Не удалось получить данные.",
    );
  }
  return data;
}

function textList(title, items, emptyText = "Не указаны.") {
  const group = element("section", undefined, "analysis-group");
  group.append(element("h4", title));
  if (items.length === 0) group.append(element("p", emptyText, "muted"));
  else {
    const ul = element("ul", undefined, "analysis-list");
    for (const item of items) ul.append(element("li", item));
    group.append(ul);
  }
  return group;
}

function sourceLabel(pointer, data) {
  if (pointer.startsWith("/case/")) return "Обращение и письмо клиента";
  const item = /^\/order\/items\/(\d+)(?:\/|$)/.exec(pointer);
  if (item) return `Товарная позиция ${data.order.items[Number(item[1])]?.line_id ?? ""}`.trim();
  if (pointer.startsWith("/order")) return `Заказ ${data.order.order_number}`;
  const history = /^\/return_history\/(\d+)(?:\/|$)/.exec(pointer);
  if (history) return `История ${data.return_history[Number(history[1])]?.record_id ?? ""}`.trim();
  if (pointer.startsWith("/computed_facts")) return "Вычисленные сведения";
  return "Источник";
}

function renderAnalysisResult(result, data) {
  const node = element("div", undefined, "analysis-result");
  node.dataset.analysisId = String(result.id);
  const route = element("div", undefined, "analysis-route");
  route.dataset.route = result.route;
  route.append(element("p", "Предложенный маршрут", "eyebrow"),
    element("h4", routeLabels[result.route]), element("code", result.route));
  node.append(element("p", `Сохранённый результат №${result.id} · ${dateText(result.created_at)}`, "analysis-meta"), route);
  const rationale = element("section", undefined, "analysis-group");
  rationale.append(element("h4", "Обоснование"), element("p", result.rationale, "analysis-rationale"));
  node.append(rationale);

  const facts = element("section", undefined, "analysis-group analysis-facts");
  facts.append(element("h4", "Установленные факты и источники"));
  const factList = element("ol", undefined, "analysis-list");
  for (const fact of result.facts) {
    const item = element("li");
    item.append(element("p", fact.text, "fact-text"));
    const sources = element("ul", undefined, "fact-sources");
    for (const source of fact.sources) {
      const reference = element("li");
      reference.append(element("span", sourceLabel(source, data)), element("code", source));
      sources.append(reference);
    }
    item.append(sources);
    factList.append(item);
  }
  facts.append(factList);
  node.append(facts);

  const rules = element("section", undefined, "analysis-group analysis-rules");
  rules.append(element("h4", "Применённые правила"));
  const ruleList = element("ul", undefined, "analysis-list");
  for (const rule of result.applied_rules) {
    const item = element("li");
    item.append(element("strong", rule.rule_id), element("p", rule.explanation));
    ruleList.append(item);
  }
  rules.append(ruleList);
  node.append(rules,
    textList("Недостающие сведения", result.missing_information),
    textList("Вопросы клиенту", result.questions, "Вопросов нет."),
    textList("Неопределённости и противоречия", result.uncertainties));
  if (result.escalation_reason !== null) {
    const reason = element("section", undefined, "analysis-group escalation-reason");
    reason.append(element("h4", "Причина передачи менеджеру"), element("p", result.escalation_reason));
    node.append(reason);
  }
  if (result.related_history.length > 0) {
    node.append(textList("Связанная история в обосновании агента", result.related_history.map(
      record => `${record.record_id}: ${record.explanation}`,
    )));
  }

  const drafts = element("div", undefined, "analysis-drafts");
  for (const [id, title, text] of [
    ["customer-draft", "Черновик ответа клиенту", result.customer_draft_md],
    ["manager-draft", "Черновик сообщения менеджеру", result.manager_draft_md],
  ]) {
    const draft = element("section", undefined, "draft");
    const content = element("pre", text, "draft-text");
    content.id = id;
    draft.append(element("h4", title), content);
    drafts.append(draft);
  }
  node.append(drafts);
  return node;
}

function renderAnalysisPanel(data) {
  const caseId = data.case.case_id;
  const state = analysisRequests.get(caseId);
  // A GET started before the POST completed may carry an older saved version.
  if (state?.result && state.result.id > (data.agent_result?.id ?? 0)) data.agent_result = state.result;
  const panel = element("section", undefined, "detail-section analysis-panel");
  panel.id = "analysis-panel";
  const heading = element("div", undefined, "analysis-heading");
  const button = element("button", state?.pending ? "Анализ выполняется…" :
    data.agent_result ? "Повторить анализ" : "Проанализировать обращение", "analyze-button");
  button.id = "analyze-button";
  button.type = "button";
  button.disabled = Boolean(state?.pending) || data.case.status !== "OPEN";
  button.addEventListener("click", () => startAnalysis(caseId));
  heading.append(element("h3", "Анализ обращения"), button);
  panel.append(heading, element("p", "Результат агента — рекомендация. Окончательное решение принимает менеджер.", "analysis-note"));
  if (data.case.status !== "OPEN") panel.append(element("p", "Запуск анализа доступен для открытого обращения.", "muted"));
  if (state?.pending) {
    const progress = element("p", "Ожидаем ответа агента и серверной проверки. Можно просматривать другие обращения.", "analysis-progress");
    progress.setAttribute("role", "status");
    panel.append(progress);
  }
  if (state?.error) {
    const error = element("div", undefined, "analysis-error");
    error.setAttribute("role", "alert");
    error.append(element("p", "Не удалось получить результат последнего запроса."),
      element("p", `${state.error.code}: ${state.error.message}`));
    if (state.error.code === "NETWORK_ERROR" || state.error.code === "RESPONSE_INVALID") {
      error.append(element("p", "Сервер мог продолжить обработку. Откройте карточку заново, чтобы проверить сохранённый результат."));
    } else if (data.agent_result) {
      error.append(element("p", "Ниже показан ранее сохранённый результат."));
    }
    panel.append(error);
  }
  if (data.agent_result) panel.append(renderAnalysisResult(data.agent_result, data));
  else panel.append(element("p", "Сохранённого результата анализа пока нет.", "analysis-empty muted"));
  return panel;
}

function updateAnalysisPanel(caseId) {
  if (selectedCaseId !== caseId || !currentCardData) return;
  card.querySelector("#analysis-panel")?.replaceWith(renderAnalysisPanel(currentCardData));
  updateDecisionPanel(caseId);
}

function decisionField(label, input) {
  const group = element("label", undefined, "decision-field");
  group.append(element("span", label), input);
  return group;
}

function decisionDraft(data) {
  const caseId = data.case.case_id;
  let state = decisionStates.get(caseId);
  if (!state || (!state.pending && !state.response && state.agent_result_id !== data.agent_result.id)) {
    state = {
      agent_result_id: data.agent_result.id, decision: routeDecisions[data.agent_result.route],
      summary: "", reason_code: "",
      item_line_ids: data.order.items.length === 1 ? [data.order.items[0].line_id] : [],
      facts_confirmed: false, pending: false, error: null, response: null,
    };
    decisionStates.set(caseId, state);
  }
  return state;
}

function renderDecisionPanel(data) {
  const panel = section("Решение менеджера");
  panel.id = "decision-panel";
  const state = decisionStates.get(data.case.case_id);
  if (state?.response && !data.manager_decision) {
    data.case.status = state.response.status;
    data.manager_decision = state.response.manager_decision;
  }
  const decision = data.manager_decision;
  if (decision) {
    panel.append(element("p", "Решение сохранено.", "decision-saved"), fields([
      ["Итог", statusText(decision.decision)],
      ["Дата решения", dateText(decision.created_at)], ["Версия анализа", String(decision.agent_result_id)],
      ["Код причины (reason_code)", decision.reason_code], ["Товарные позиции", decision.item_line_ids?.join(", ") || "Не уточнены"],
    ]), element("p", decision.summary, "decision-summary"));
    if (decision.authorization_reference) {
      const authorization = element("p", `Учебное разрешение на возврат: ${decision.authorization_reference}`, "authorization-reference");
      authorization.id = "authorization-reference";
      panel.append(authorization);
    } else panel.append(element("p", "Разрешение на возврат не создавалось.", "muted"));
    if (state?.refreshError) panel.append(element("p", state.refreshError, "decision-warning"));
    return panel;
  }
  if (!data.agent_result || data.case.status !== "OPEN") {
    panel.append(element("p", data.case.status === "OPEN" ? "Сначала выполните анализ обращения." : "Повторное решение для этого состояния недоступно.", "muted"));
    return panel;
  }
  const draft = decisionDraft(data);
  const form = element("form", undefined, "decision-form");
  const controls = element("fieldset");
  controls.disabled = draft.pending || Boolean(analysisRequests.get(data.case.case_id)?.pending);
  const selection = element("select");
  selection.id = "decision-choice";
  for (const [value, label] of Object.entries(decisionLabels)) {
    const option = element("option", label);
    option.value = value;
    selection.append(option);
  }
  selection.value = draft.decision;
  const reason = element("input");
  reason.id = "decision-reason-code";
  reason.value = draft.reason_code;
  reason.maxLength = 200;
  reason.required = true;
  reason.pattern = "[A-Za-z][A-Za-z0-9_]*";
  reason.title = "Латинские буквы, цифры и подчёркивание; первая — буква";
  reason.placeholder = "ITEM_DOES_NOT_WORK";
  reason.addEventListener("input", () => { draft.reason_code = reason.value; });
  const products = element("fieldset", undefined, "decision-products");
  products.append(element("legend", "Товары, к которым относится решение"));
  for (const item of data.order.items) {
    const checkbox = element("input");
    checkbox.type = "checkbox";
    checkbox.value = item.line_id;
    checkbox.checked = draft.item_line_ids.includes(item.line_id);
    checkbox.addEventListener("change", () => {
      draft.item_line_ids = Array.from(products.querySelectorAll("input:checked"), input => input.value);
    });
    const label = element("label", undefined, "decision-checkbox");
    label.append(checkbox, element("span", item.name));
    products.append(label);
  }
  const summary = element("textarea");
  summary.id = "decision-summary";
  summary.value = draft.summary;
  summary.required = true;
  summary.maxLength = 4000;
  summary.rows = 4;
  summary.placeholder = "Опишите результат обработки обращения";
  summary.addEventListener("input", () => { draft.summary = summary.value; });
  const confirmed = element("input");
  confirmed.id = "decision-confirmed";
  confirmed.type = "checkbox";
  confirmed.checked = draft.facts_confirmed;
  confirmed.addEventListener("change", () => { draft.facts_confirmed = confirmed.checked; });
  const confirmation = element("label", undefined, "decision-checkbox decision-confirmation");
  confirmation.append(confirmed, element("span", "Подтверждаю проверку обязательных сведений, условий категории и истории обращений."));
  const effect = element("p", undefined, "decision-effect");
  const submit = element("button", undefined, "analyze-button");
  submit.id = "save-decision";
  submit.type = "submit";
  function updateChoice() {
    draft.decision = selection.value;
    const approve = selection.value === "RETURN_AUTHORIZED";
    confirmation.hidden = !approve;
    confirmed.required = approve;
    if (!approve) { confirmed.checked = false; draft.facts_confirmed = false; }
    effect.textContent = approve ? "После сохранения будет создано учебное разрешение на возврат." : "Решение изменит статус обращения. Разрешение на возврат не создаётся.";
    submit.textContent = draft.pending ? "Сохранение…" :
      selection.value === routeDecisions[data.agent_result.route] ? "Подтвердить рекомендацию" : "Сохранить изменённое решение";
  }
  selection.addEventListener("change", updateChoice);
  updateChoice();
  controls.append(decisionField("Окончательное решение", selection), products,
    decisionField("Код причины (reason_code)", reason),
    decisionField("Описание обработки (summary)", summary), confirmation, effect, submit);
  form.append(controls);
  form.addEventListener("submit", event => {
    event.preventDefault();
    if (form.reportValidity()) saveDecision(data.case.case_id, draft);
  });
  panel.append(element("p", "Проверьте рекомендацию и источники. Вы можете подтвердить предложенный исход или выбрать другое решение.", "analysis-note"), form);
  if (controls.disabled && !draft.pending) panel.append(element("p", "Дождитесь завершения анализа перед решением.", "muted"));
  if (draft.error) {
    const error = element("p", `${draft.error.code}: ${draft.error.message}`, "analysis-error");
    error.setAttribute("role", "alert");
    panel.append(error);
  }
  return panel;
}

function updateDecisionPanel(caseId) {
  if (selectedCaseId === caseId && currentCardData) {
    card.querySelector("#decision-panel")?.replaceWith(renderDecisionPanel(currentCardData));
  }
}

function updateQueueStatus(caseId, status) {
  for (const button of list.querySelectorAll("button")) {
    if (button.dataset.caseId === caseId) button.querySelector(".queue-status").textContent = statusLabels[status] || status;
  }
}

async function saveDecision(caseId, draft) {
  if (draft.pending || selectedCaseId !== caseId || currentCardData?.case.status !== "OPEN") return;
  const payload = {
    agent_result_id: draft.agent_result_id, decision: draft.decision,
    summary: draft.summary, reason_code: draft.reason_code,
    item_line_ids: draft.item_line_ids, facts_confirmed: draft.facts_confirmed,
  };
  draft.pending = true;
  draft.error = null;
  updateDecisionPanel(caseId);
  try {
    const response = await fetchJSON(`/api/cases/${encodeURIComponent(caseId)}/decision`, undefined,
      {method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(payload)});
    if (!response.manager_decision || response.manager_decision.case_id !== caseId || !Object.hasOwn(decisionLabels, response.status)) {
      throw new APIError("RESPONSE_INVALID", "Сервер не подтвердил сохранение решения. Откройте карточку заново.");
    }
    draft.response = response;
    updateQueueStatus(caseId, response.status);
    if (selectedCaseId === caseId && currentCardData) {
      currentCardData.case.status = response.status;
      currentCardData.manager_decision = response.manager_decision;
      renderCard(currentCardData);
    }
    try {
      const fresh = await fetchJSON(`/api/cases/${encodeURIComponent(caseId)}`);
      if (selectedCaseId === caseId) renderCard(fresh);
    } catch {
      draft.refreshError = "Решение сохранено. Не удалось обновить историю — откройте карточку заново.";
    }
  } catch (error) {
    draft.error = {code: error.code || "REQUEST_FAILED", message: error.message};
    if (draft.error.code === "NETWORK_ERROR" || draft.error.code === "RESPONSE_INVALID") {
      draft.error.message += " Откройте карточку заново, чтобы проверить, сохранилось ли решение.";
    }
  } finally {
    draft.pending = false;
    updateDecisionPanel(caseId);
  }
}

function isSavedAnalysis(result, caseId) {
  const texts = value => Array.isArray(value) && value.every(text => typeof text === "string");
  return result && typeof result === "object" && !("error" in result) && result.case_id === caseId &&
    Number.isInteger(result.id) && result.id > 0 && Object.hasOwn(routeLabels, result.route) &&
    [result.created_at, result.rationale, result.customer_draft_md, result.manager_draft_md].every(value => typeof value === "string") &&
    [result.missing_information, result.questions, result.uncertainties].every(texts) &&
    (result.escalation_reason === null || typeof result.escalation_reason === "string") &&
    Array.isArray(result.facts) && result.facts.every(fact => fact && typeof fact.text === "string" && texts(fact.sources)) &&
    Array.isArray(result.applied_rules) && result.applied_rules.every(rule => rule && typeof rule.rule_id === "string" && typeof rule.explanation === "string") &&
    Array.isArray(result.related_history) && result.related_history.every(record => record && typeof record.record_id === "string" && typeof record.explanation === "string");
}

async function startAnalysis(caseId) {
  if (analysisRequests.get(caseId)?.pending || selectedCaseId !== caseId || currentCardData?.case.status !== "OPEN") return;
  const state = {pending: true, error: null, result: null};
  analysisRequests.set(caseId, state);
  updateAnalysisPanel(caseId);
  try {
    // Switching cards must not cancel a POST whose server-side work continues.
    const response = await fetchJSON(`/api/cases/${encodeURIComponent(caseId)}/analyze`, undefined, {method: "POST"});
    const result = response.analysis;
    if (!isSavedAnalysis(result, caseId)) {
      throw new APIError("RESPONSE_INVALID", "Сервер не вернул сохранённый результат для этого обращения.");
    }
    state.result = result;
  } catch (error) {
    state.error = {code: error.code || "REQUEST_FAILED", message: error.message};
  } finally {
    state.pending = false;
    updateAnalysisPanel(caseId);
  }
}

function renderCard(data) {
  const savedDecision = decisionStates.get(data.case.case_id)?.response;
  if (savedDecision && !data.manager_decision) {
    data.manager_decision = savedDecision.manager_decision;
    data.case.status = savedDecision.status;
  }
  currentCardData = data;
  const {case: currentCase, order, return_history: history} = data;
  const header = element("div", undefined, "card-heading");
  const heading = element("div");
  const id = element("p", currentCase.case_id, "eyebrow");
  id.id = "selected-case-id";
  heading.append(id, element("h2", currentCase.subject));
  header.append(heading, element("span", statusText(currentCase.status), "badge"));

  const letter = section("Письмо покупателя");
  letter.append(fields([
    ["Отправитель", currentCase.sender_name],
    ["Дата поступления", dateText(currentCase.opened_at)],
    ["Канал", currentCase.channel],
  ]), element("p", currentCase.letter, "letter"));

  const orderSection = section(`Заказ ${order.order_number}`);
  orderSection.append(fields([
    ["Покупатель", order.customer_name],
    ["Город доставки", order.delivery_city],
    ["Дата заказа", dateText(order.created_at)],
    ["Дата доставки", dateText(order.delivered_at)],
    ["Статус заказа", statusText(order.status)],
  ]));
  const products = element("div", undefined, "products");
  for (const item of order.items) {
    const product = element("article", undefined, "product");
    product.append(element("h4", item.name), fields([
      ["Позиция", item.line_id], ["Артикул", item.sku],
      ["Категория", categoryLabels[item.category] || item.category],
      ["Количество", String(item.quantity)], ["Цена за единицу", money.format(item.price_rub)],
    ]));
    products.append(product);
  }
  orderSection.append(element("h4", "Товарные позиции", "items-heading"), products);

  const historySection = section("История обращений по заказу");
  if (history.length === 0) {
    historySection.append(element("p", "Предыдущих обращений по этому заказу нет.", "muted"));
  } else {
    for (const record of history) {
      const entry = element("article", undefined, "history-entry");
      entry.append(element("h4", record.record_id), fields([
        ["Статус", statusText(record.status)], ["Основание", record.reason_code],
        ["Открыто", dateText(record.opened_at)], ["Закрыто", dateText(record.closed_at)],
        ["Номер разрешения", record.authorization_reference ?? "Не выдавалось"],
        ["Связанное обращение", record.case_id], ["Товарные позиции", record.item_line_ids?.join(", ") || record.line_id],
      ]), element("p", record.summary, "history-summary"));
      historySection.append(entry);
    }
  }
  card.replaceChildren(header, letter, renderAnalysisPanel(data), renderDecisionPanel(data), orderSection, historySection);
  if (document.body.dataset.development === "true") {
    const preview = element("details", undefined, "prompt-preview detail-section");
    preview.append(element("summary", "Контекст и промпт · разработка"));
    const button = element("button", "Сформировать контекст и промпт", "preview-button");
    button.type = "button";
    const output = element("div");
    const signal = cardRequest.signal;
    button.addEventListener("click", async () => {
      button.disabled = true;
      output.replaceChildren(element("p", "Подготовка контекста…", "muted"));
      try {
        const result = await fetchJSON(`/api/cases/${encodeURIComponent(currentCase.case_id)}/prompt-preview`, signal);
        if (signal.aborted) return;
        const messages = element("div", undefined, "preview-messages");
        for (const message of result.messages) {
          const block = element("section");
          block.append(element("h4", `Сообщение ${message.role}`),
            element("pre", message.content, `prompt-${message.role}`));
          messages.append(block);
        }
        output.replaceChildren(
          element("h4", "Входной JSON"),
          element("pre", JSON.stringify(result.input, null, 2), "preview-json"),
          element("h4", "Промпт: сообщения system и user"),
          messages,
        );
      } catch (error) {
        if (!signal.aborted) {
          const message = element("p", "Не удалось подготовить контекст. " + error.message, "error");
          message.setAttribute("role", "alert");
          output.replaceChildren(message);
        }
      } finally {
        if (!signal.aborted) button.disabled = false;
      }
    });
    preview.append(button, output);
    card.append(preview);
  }
}

async function selectCase(caseId) {
  selectedCaseId = caseId;
  currentCardData = null;
  cardRequest?.abort();
  const request = new AbortController();
  cardRequest = request;
  for (const button of list.querySelectorAll("button")) {
    if (button.dataset.caseId === caseId) button.setAttribute("aria-current", "true");
    else button.removeAttribute("aria-current");
  }
  card.setAttribute("aria-busy", "true");
  card.replaceChildren(element("p", "Загрузка карточки…", "empty-state"));
  try {
    const data = await fetchJSON(`/api/cases/${encodeURIComponent(caseId)}`, request.signal);
    if (!request.signal.aborted) renderCard(data);
  } catch (error) {
    if (!request.signal.aborted) {
      const message = element("p", "Не удалось загрузить карточку. " + error.message, "message error");
      message.setAttribute("role", "alert");
      card.replaceChildren(message);
    }
  } finally {
    if (!request.signal.aborted) card.setAttribute("aria-busy", "false");
  }
}

async function loadQueue() {
  try {
    const {cases} = await fetchJSON("/api/cases");
    document.querySelector("#case-count").textContent = String(cases.length);
    queueMessage.hidden = cases.length > 0;
    queueMessage.textContent = "Обращений пока нет.";
    for (const currentCase of cases) {
      const button = element("button", undefined, "case-button");
      button.type = "button";
      button.dataset.caseId = currentCase.case_id;
      const top = element("span", undefined, "case-top");
      top.append(element("span", currentCase.case_id, "case-number"),
        element("span", statusLabels[currentCase.status] || currentCase.status, "queue-status"));
      const time = element("time", dateText(currentCase.opened_at), "case-date");
      time.dateTime = currentCase.opened_at;
      button.append(top, element("span", currentCase.subject, "case-subject"),
        element("span", `Заказ ${currentCase.order_number}`, "muted"), time);
      button.addEventListener("click", () => selectCase(currentCase.case_id));
      list.append(button);
    }
    if (cases.length > 0) await selectCase(cases[0].case_id);
  } catch (error) {
    queueMessage.textContent = "Не удалось загрузить очередь. " + error.message;
    queueMessage.classList.add("error");
    queueMessage.setAttribute("role", "alert");
  }
}

loadQueue();
