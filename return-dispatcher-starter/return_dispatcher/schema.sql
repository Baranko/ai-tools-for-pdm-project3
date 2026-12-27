CREATE TABLE IF NOT EXISTS orders (
    order_number TEXT PRIMARY KEY,
    customer_name TEXT NOT NULL,
    created_at TEXT NOT NULL,
    delivered_at TEXT,
    status TEXT NOT NULL,
    delivery_city TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS order_items (
    order_number TEXT NOT NULL REFERENCES orders(order_number),
    line_id TEXT NOT NULL,
    sku TEXT NOT NULL,
    name TEXT NOT NULL,
    category TEXT NOT NULL,
    quantity INTEGER NOT NULL CHECK (quantity > 0),
    price_rub INTEGER NOT NULL CHECK (price_rub >= 0),
    PRIMARY KEY (order_number, line_id)
);

CREATE TABLE IF NOT EXISTS cases (
    case_id TEXT PRIMARY KEY,
    order_number TEXT NOT NULL REFERENCES orders(order_number),
    status TEXT NOT NULL,
    opened_at TEXT NOT NULL,
    channel TEXT NOT NULL,
    sender_name TEXT NOT NULL,
    subject TEXT NOT NULL,
    letter TEXT NOT NULL,
    UNIQUE (case_id, order_number)
);
CREATE INDEX IF NOT EXISTS cases_order_idx ON cases(order_number);

-- Results are append-only by convention: the largest id is the current result.
-- Earlier analyses remain available and decisions reference a specific version.
CREATE TABLE IF NOT EXISTS agent_results (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    case_id TEXT NOT NULL REFERENCES cases(case_id),
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    route TEXT NOT NULL CHECK (route IN (
        'RECOMMEND_APPROVE', 'RECOMMEND_DENY', 'NEED_MORE_INFORMATION',
        'MANUAL_REVIEW', 'DUPLICATE_OR_PROCESSED'
    )),
    rationale TEXT NOT NULL,
    facts_json TEXT NOT NULL CHECK (json_valid(facts_json)),
    applied_rules_json TEXT NOT NULL CHECK (json_valid(applied_rules_json)),
    missing_information_json TEXT NOT NULL CHECK (json_valid(missing_information_json)),
    questions_json TEXT NOT NULL CHECK (json_valid(questions_json)),
    uncertainties_json TEXT NOT NULL CHECK (json_valid(uncertainties_json)),
    escalation_reason TEXT,
    related_history_json TEXT NOT NULL CHECK (json_valid(related_history_json)),
    customer_draft_md TEXT NOT NULL,
    manager_draft_md TEXT NOT NULL,
    UNIQUE (id, case_id)
);
CREATE INDEX IF NOT EXISTS agent_results_case_idx ON agent_results(case_id, id DESC);

CREATE TABLE IF NOT EXISTS manager_decisions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    case_id TEXT NOT NULL REFERENCES cases(case_id),
    agent_result_id INTEGER NOT NULL,
    decision TEXT NOT NULL,
    summary TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    FOREIGN KEY (agent_result_id, case_id) REFERENCES agent_results(id, case_id),
    UNIQUE (id, case_id)
);
CREATE INDEX IF NOT EXISTS manager_decisions_case_idx ON manager_decisions(case_id);
CREATE UNIQUE INDEX IF NOT EXISTS manager_decisions_one_per_case ON manager_decisions(case_id);

CREATE TABLE IF NOT EXISTS return_history (
    record_id TEXT PRIMARY KEY,
    order_number TEXT NOT NULL REFERENCES orders(order_number),
    case_id TEXT,
    line_id TEXT,
    manager_decision_id INTEGER,
    opened_at TEXT NOT NULL,
    closed_at TEXT,
    status TEXT NOT NULL,
    reason_code TEXT NOT NULL,
    summary TEXT NOT NULL,
    authorization_reference TEXT UNIQUE,
    source_json TEXT CHECK (source_json IS NULL OR json_valid(source_json)),
    FOREIGN KEY (case_id, order_number) REFERENCES cases(case_id, order_number),
    FOREIGN KEY (order_number, line_id) REFERENCES order_items(order_number, line_id),
    FOREIGN KEY (manager_decision_id, case_id) REFERENCES manager_decisions(id, case_id),
    CHECK (manager_decision_id IS NULL OR case_id IS NOT NULL),
    CHECK (
        (status = 'RETURN_AUTHORIZED' AND authorization_reference IS NOT NULL)
        OR (status <> 'RETURN_AUTHORIZED' AND authorization_reference IS NULL)
    )
);
CREATE INDEX IF NOT EXISTS return_history_order_idx ON return_history(order_number);
CREATE INDEX IF NOT EXISTS return_history_case_idx ON return_history(case_id);
CREATE UNIQUE INDEX IF NOT EXISTS return_history_record_order ON return_history(record_id, order_number);
CREATE UNIQUE INDEX IF NOT EXISTS return_history_one_decision_per_case
    ON return_history(case_id) WHERE manager_decision_id IS NOT NULL;

-- A single decision/authorization can cover several positions of one order.
CREATE TABLE IF NOT EXISTS return_history_items (
    record_id TEXT NOT NULL,
    order_number TEXT NOT NULL,
    line_id TEXT NOT NULL,
    PRIMARY KEY (record_id, line_id),
    FOREIGN KEY (record_id, order_number) REFERENCES return_history(record_id, order_number),
    FOREIGN KEY (order_number, line_id) REFERENCES order_items(order_number, line_id)
);

CREATE TABLE IF NOT EXISTS audit_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    case_id TEXT NOT NULL REFERENCES cases(case_id),
    agent_result_id INTEGER,
    manager_decision_id INTEGER,
    event_type TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    used_data_json TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(used_data_json)),
    details_json TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(details_json)),
    previous_status TEXT,
    new_status TEXT,
    FOREIGN KEY (agent_result_id, case_id) REFERENCES agent_results(id, case_id),
    FOREIGN KEY (manager_decision_id, case_id) REFERENCES manager_decisions(id, case_id)
);
CREATE INDEX IF NOT EXISTS audit_log_case_idx ON audit_log(case_id, id);
