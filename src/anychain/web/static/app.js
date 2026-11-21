const POLL_MS = 800;
const HASH_RE = /^0x[0-9a-fA-F]{64}$/;
const STAGES = [
  ["facts", "Read the transaction"],
  ["diagnosis", "Diagnose the outcome"],
  ["grounding", "Find the contract source code"],
  ["explanation", "Write the explanation"],
];
const CATEGORY_LABELS = {
  out_of_gas: "Out of gas",
  slippage: "Slippage protection",
  insufficient_liquidity: "Insufficient liquidity",
  insufficient_balance: "Insufficient balance",
  insufficient_allowance: "Insufficient allowance",
  token_transfer_failed: "Token transfer failed",
  permission: "Permission denied",
  invalid_signature: "Invalid signature",
  deadline_expired: "Deadline expired",
  paused: "Contract paused",
  already_processed: "Already processed",
  wrong_native_value: "Wrong ETH value",
  invalid_input: "Invalid input",
  arithmetic_error: "Arithmetic error",
  assertion_failed: "Assertion failed",
  unrecognized_reason: "Unrecognized reason",
  unknown_custom_error: "Unknown custom error",
  no_revert_reason: "No revert reason",
  unknown: "Unknown",
};

const CONFIDENCE_HINTS = {
  high: "The revert reason names the problem explicitly.",
  medium: "Inferred from the name of the custom error.",
  low: "The error was not recognized; the category is a best guess.",
};

const $ = (selector, root = document) => root.querySelector(selector);
const els = {
  main: $("#main"),
  form: $("#form"),
  hash: $("#hash"),
  network: $("#network"),
  submit: $("#submit"),
  error: $("#form-error"),
  result: $("#result"),
  model: $("#model"),
};

const state = {
  networks: new Map(),
  llm: null,
  analysis: null,
  timer: null,
  starts: new Map(), // timer key -> client timestamp when that step started
  rendered: new Map(), // region -> last HTML, to avoid re-rendering unchanged parts
};

/* ---------- helpers ---------- */

const esc = (value) =>
  String(value ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c]);

const short = (hex) => (hex && hex.length > 14 ? `${hex.slice(0, 6)}…${hex.slice(-4)}` : hex || "");

function duration(ms) {
  if (ms == null) return "";
  if (ms < 1000) return `${Math.round(ms)} ms`;
  const s = ms / 1000;
  if (s < 60) return `${s.toFixed(1)} s`;
  return `${Math.floor(s / 60)}:${String(Math.floor(s % 60)).padStart(2, "0")}`;
}

function clock(ms) {
  const s = Math.max(0, Math.floor(ms / 1000));
  return `${Math.floor(s / 60)}:${String(s % 60).padStart(2, "0")}`;
}

function explorer() {
  return state.networks.get(state.analysis?.network)?.explorer || "";
}

function addressLink(address, label) {
  if (!address) return "—";
  const text = label ? `${esc(label)} <span class="addr">${esc(short(address))}</span>` : `<span class="addr">${esc(short(address))}</span>`;
  const base = explorer();
  return base
    ? `<a href="${esc(base)}/address/${esc(address)}" target="_blank" rel="noopener" title="${esc(address)}">${text}</a>`
    : `<span title="${esc(address)}">${text}</span>`;
}

const ICON_COPY = '<svg viewBox="0 0 16 16" aria-hidden="true"><rect x="5" y="5" width="8.5" height="8.5" rx="2"/><path d="M3 10.5V4a1.5 1.5 0 011.5-1.5H10"/></svg>';
const ICON_CHECK = '<svg viewBox="0 0 16 16" aria-hidden="true"><path d="M3 8.5l3.2 3L13 4.5"/></svg>';

/* ---------- markdown (the LLM answer) ---------- */

function inline(text, sources) {
  let html = esc(text);
  html = html.replace(/`([^`]+)`/g, "<code>$1</code>");
  html = html.replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>");
  html = html.replace(/\[(S\d+)\]/g, (match, id) => {
    const source = sources.get(id);
    if (!source) return `<span class="cite" title="Unknown source">${esc(id.slice(1))}</span>`;
    return `<a class="cite" data-sid="${id}" href="${esc(source.url)}" target="_blank" rel="noopener" title="${esc(source.title)}">${esc(id.slice(1))}</a>`;
  });
  return html;
}

function markdown(text, sources) {
  const out = [];
  let list = null;
  let paragraph = [];
  const flushParagraph = () => {
    if (paragraph.length) out.push(`<p>${inline(paragraph.join(" "), sources)}</p>`);
    paragraph = [];
  };
  const flushList = () => {
    if (list) out.push(`<${list.tag}>${list.items.map((i) => `<li>${inline(i, sources)}</li>`).join("")}</${list.tag}>`);
    list = null;
  };
  for (const raw of text.split("\n")) {
    const line = raw.trim();
    const bullet = line.match(/^([-*•]|\d+[.)])\s+(.*)$/);
    const hash = line.match(/^#{1,4}\s+(.*)$/);
    const boldHead = line.match(/^\*\*([^*]{1,48})\*\*:?\s*(.*)$/);
    if (!line) {
      flushParagraph();
      flushList();
    } else if (bullet) {
      flushParagraph();
      const tag = /\d/.test(bullet[1]) ? "ol" : "ul";
      if (list && list.tag !== tag) flushList();
      list ??= { tag, items: [] };
      list.items.push(bullet[2]);
    } else if (hash || (boldHead && !paragraph.length)) {
      flushParagraph();
      flushList();
      const title = (hash ? hash[1] : boldHead[1]).replace(/\*\*/g, "").replace(/:$/, "");
      out.push(`<h3>${inline(title, sources)}</h3>`);
      if (boldHead && boldHead[2]) paragraph.push(boldHead[2]);
    } else {
      flushList();
      paragraph.push(line);
    }
  }
  flushParagraph();
  flushList();
  return out.join("");
}

/* ---------- API ---------- */

async function api(path, options = {}) {
  const response = await fetch(path, {
    headers: { "Content-Type": "application/json" },
    ...options,
  });
  const body = await response.json().catch(() => ({}));
  if (!response.ok) {
    const detail = Array.isArray(body.detail) ? body.detail.map((d) => d.msg).join("; ") : body.detail;
    throw new Error(detail || `Request failed (${response.status})`);
  }
  return body;
}

async function loadNetworks() {
  const data = await api("/api/networks");
  state.llm = data.llm;
  for (const network of data.networks) state.networks.set(network.id, network);
  els.network.innerHTML = data.networks
    .map((n) => `<option value="${esc(n.id)}">${esc(n.name)}</option>`)
    .join("");
  if (data.default) els.network.value = data.default;
  els.model.hidden = false;
  if (data.llm) {
    els.model.textContent = data.llm.model;
    els.model.title = `Explanations by ${data.llm.provider}/${data.llm.model}`;
  } else {
    els.model.textContent = "No language model";
    els.model.classList.add("is-off");
  }
}

async function start(hash, network) {
  els.error.textContent = "";
  if (!HASH_RE.test(hash)) {
    els.error.textContent = "That is not a transaction hash. It should be 0x followed by 64 hex characters.";
    els.hash.focus();
    return;
  }
  els.submit.disabled = true;
  try {
    const analysis = await api("/api/analyses", {
      method: "POST",
      body: JSON.stringify({ tx_hash: hash, network }),
    });
    const url = new URL(location.href);
    url.searchParams.set("tx", hash);
    url.searchParams.set("network", network);
    history.replaceState(null, "", url);
    state.starts.clear();
    state.rendered.clear();
    els.result.innerHTML = "";
    show(analysis);
  } catch (error) {
    els.error.textContent = error.message;
  } finally {
    els.submit.disabled = false;
  }
}

async function ask(question) {
  const analysis = state.analysis;
  if (!analysis || !question.trim()) return;
  try {
    show(await api(`/api/analyses/${analysis.id}/questions`, {
      method: "POST",
      body: JSON.stringify({ question }),
    }));
  } catch (error) {
    const note = $("#ask-note");
    if (note) note.textContent = error.message;
  }
}

function isBusy(analysis) {
  return (
    ["analyzing", "explaining"].includes(analysis.phase) ||
    analysis.questions.some((q) => q.status === "queued" || q.status === "running")
  );
}

function show(analysis) {
  state.analysis = analysis;
  els.main.classList.remove("is-empty");
  els.result.hidden = false;
  render(analysis);
  clearTimeout(state.timer);
  if (isBusy(analysis)) state.timer = setTimeout(poll, POLL_MS);
}

async function poll() {
  const current = state.analysis;
  if (!current) return;
  try {
    const next = await api(`/api/analyses/${current.id}`);
    if (state.analysis?.id === next.id) show(next);
  } catch {
    state.timer = setTimeout(poll, POLL_MS * 3);
  }
}

/* ---------- rendering ---------- */

function region(name, html, enter = false) {
  const el = document.getElementById(`r-${name}`);
  if (!el || state.rendered.get(name) === html) return;
  const first = !state.rendered.has(name) || state.rendered.get(name) === "";
  state.rendered.set(name, html);
  el.innerHTML = html;
  if (enter && first && html) {
    el.classList.remove("enter");
    void el.offsetWidth;
    el.classList.add("enter");
  }
}

function render(analysis) {
  if (!$("#r-head")) {
    els.result.innerHTML = `
      <div id="r-head"></div>
      <div class="report">
        <div class="col-main">
          <section class="section" aria-labelledby="explanation-title">
            <h2 class="section-title" id="explanation-title">Explanation</h2>
            <div id="r-explanation"></div>
          </section>
          <section class="chat" id="chat" aria-label="Questions about this transaction" hidden>
            <div id="r-thread"></div>
            <div id="r-suggest"></div>
            <form class="ask" id="ask-form">
              <label class="visually-hidden" for="ask-input">Ask about this transaction</label>
              <input id="ask-input" type="text" autocomplete="off" maxlength="2000" placeholder="Ask about this transaction">
              <button class="btn btn-primary" type="submit" id="ask-submit">Ask</button>
            </form>
            <p class="ask-note" id="ask-note"></p>
          </section>
        </div>
        <aside class="col-side" id="r-side" aria-label="Facts"></aside>
      </div>
      <details class="trace" id="trace">
        <summary id="r-trace-summary"></summary>
        <div class="trace-body" id="r-trace"></div>
      </details>`;
    $("#ask-form").addEventListener("submit", (event) => {
      event.preventDefault();
      const input = $("#ask-input");
      const question = input.value.trim();
      if (!question) return;
      input.value = "";
      ask(question);
    });
  }

  if (analysis.phase === "failed") {
    region("head", "");
    els.result.querySelector(".report").hidden = true;
    region("trace-summary", traceSummary(analysis));
    region("trace", traceBody(analysis));
    renderFailure(analysis);
    return;
  }
  els.result.querySelector(".report").hidden = false;
  $("#r-failure")?.remove();

  const report = analysis.report;
  const sources = new Map((report?.sources || []).map((s) => [s.id, s]));
  region("head", report ? head(report) : headPending(analysis), true);
  region("explanation", explanation(analysis, sources));
  region("side", report ? side(report) : skeleton(), Boolean(report));
  renderChat(analysis, sources);
  region("trace-summary", traceSummary(analysis));
  region("trace", traceBody(analysis));
  tick();
}

function renderFailure(analysis) {
  let box = $("#r-failure");
  if (!box) {
    box = document.createElement("div");
    box.id = "r-failure";
    box.className = "failure-box enter";
    els.result.prepend(box);
  }
  const html = `
    <h2>This transaction could not be analyzed</h2>
    <p>${esc(analysis.error)}</p>
    <button class="btn btn-quiet" type="button" id="retry">Try again</button>`;
  if (box.dataset.html !== html) {
    box.dataset.html = html;
    box.innerHTML = html;
    $("#retry").addEventListener("click", () => start(analysis.tx_hash, analysis.network));
  }
}

function headPending(analysis) {
  const network = state.networks.get(analysis.network);
  return `
    <div class="tx-head">
      <div class="tx-head-row">
        <span class="status">Reading</span>
        <span class="tx-hash">${esc(analysis.tx_hash)}</span>
      </div>
      <h1 class="tx-title">Reading the transaction on ${esc(network?.name || analysis.network)}…</h1>
    </div>`;
}

function title(facts, diagnosis) {
  if (facts.status === "failed" && diagnosis) return diagnosis.headline;
  if (facts.kind === "native_transfer") {
    return `Sent ${facts.value.formatted} to ${short(facts.target?.address)}`;
  }
  if (facts.kind === "contract_creation") return "Deployed a new contract";
  const call = facts.call;
  const contract = facts.target?.implementation_label || facts.target?.label || short(facts.target?.address);
  if (call?.function) return `Called ${call.function} on ${contract}`;
  return `Called an unknown function on ${contract}`;
}

function head(report) {
  const facts = report.facts;
  const failed = facts.status === "failed";
  const statusClass = failed ? "is-failed" : facts.status === "success" ? "is-success" : "";
  const statusText = failed ? "Failed" : facts.status === "success" ? "Succeeded" : facts.status;
  const txLink = report.sources.find((s) => s.kind === "explorer")?.url;
  const time = facts.timestamp ? new Date(facts.timestamp).toLocaleString() : null;
  const meta = [
    ["Network", esc(facts.network)],
    facts.block_number != null ? ["Block", esc(facts.block_number.toLocaleString("en-US"))] : null,
    time ? ["Time", esc(time)] : null,
    facts.fee ? ["Fee", esc(facts.fee.formatted)] : null,
  ].filter(Boolean);
  return `
    <div class="tx-head">
      <div class="tx-head-row">
        <span class="status ${statusClass}">${esc(statusText)}</span>
        <span class="tx-hash" title="${esc(facts.hash)}">${esc(short(facts.hash))}</span>
        <button class="copy" type="button" data-copy="${esc(facts.hash)}" aria-label="Copy transaction hash">${ICON_COPY}</button>
        ${txLink ? `<a class="ext" href="${esc(txLink)}" target="_blank" rel="noopener">View on explorer</a>` : ""}
      </div>
      <h1 class="tx-title">${esc(title(facts, report.diagnosis))}</h1>
      <ul class="tx-meta">${meta.map(([k, v]) => `<li>${k} <b>${v}</b></li>`).join("")}</ul>
    </div>`;
}

function stageTimes(analysis) {
  const events = analysis.trace[0]?.events || [];
  const marks = events.filter((e) => e.event === "stage").map((e) => [e.details.stage, e.at_ms]);
  const ready = events.find((e) => e.event === "facts_ready")?.at_ms;
  const times = new Map();
  marks.forEach(([stage, at], i) => {
    const end = marks[i + 1]?.[1] ?? (stage === "grounding" ? ready : undefined);
    times.set(stage, { at, took: end != null ? end - at : null });
  });
  return times;
}

function progress(analysis) {
  const times = stageTimes(analysis);
  const current = analysis.phase === "explaining" ? "explanation" : [...times.keys()].pop() || "facts";
  const currentIndex = STAGES.findIndex(([key]) => key === current);
  const llm = analysis.llm || state.llm;
  const rows = STAGES.map(([key, label], i) => {
    const status = i < currentIndex ? "is-done" : i === currentIndex ? "is-active" : "";
    let time = "";
    if (status === "is-done") time = duration(times.get(key)?.took);
    if (status === "is-active") time = `<span data-timer="stage-${analysis.id}-${key}" data-elapsed="${key === "explanation" ? analysis.phase_elapsed_ms : analysis.elapsed_ms - (times.get(key)?.at || 0)}"></span>`;
    const text = key === "explanation" && llm ? `${label} with ${esc(llm.model)}` : label;
    return `<li class="${status}"><span class="dot"></span><span>${text}</span><span class="time">${time}</span></li>`;
  });
  const local = llm?.provider === "ollama" && analysis.phase === "explaining";
  return `
    <ol class="progress">${rows.join("")}</ol>
    <div class="bar" role="progressbar" aria-label="Working"></div>
    ${local ? '<p class="progress-note">The diagnosis and facts on the right are already final. A local model usually needs 1 to 2 minutes to write the explanation.</p>' : ""}`;
}

function explanation(analysis, sources) {
  const report = analysis.report;
  if (analysis.phase === "analyzing" || (analysis.phase === "explaining" && !report?.answer)) {
    return progress(analysis);
  }
  if (report?.answer) return answerBlock(report.answer, sources);
  const reason = report?.llm_error || "The language model did not answer.";
  return `
    <p class="answer">The facts, diagnosis and sources on this page come from the explorer, the RPC node and the contract code, without AI.</p>
    <div class="notice">AI explanation unavailable: ${esc(reason)}</div>`;
}

function answerBlock(answer, sources) {
  const warnings = answer.check?.warnings || [];
  const meta = [
    `${esc(answer.provider)}/${esc(answer.model)}`,
    answer.duration_ms ? duration(answer.duration_ms) : null,
    answer.check?.citations?.length ? `Cites sources ${answer.check.citations.map((id) => id.slice(1)).join(", ")}` : null,
  ].filter(Boolean);
  return `
    <div class="answer">${markdown(answer.text, sources)}</div>
    ${warnings.map((w) => `<div class="notice">${esc(w)}</div>`).join("")}
    <div class="answer-foot">${meta.map((m) => `<span>${m}</span>`).join("")}</div>`;
}

function skeleton() {
  return `<div class="skeleton" aria-hidden="true">${"<span></span>".repeat(9)}</div>`;
}

function side(report) {
  const facts = report.facts;
  const parts = [];
  if (report.diagnosis) parts.push(diagnosisCard(report));
  parts.push(`<section class="section"><h2 class="section-title">Transaction</h2>${factList(facts)}</section>`);
  if (facts.transfers.length) parts.push(transfers(facts));
  if (facts.events.length) parts.push(events(facts));
  const notes = report.grounding?.security_notes || [];
  if (notes.length) parts.push(securityNotes(notes));
  const gaps = [...facts.gaps, ...(report.grounding?.gaps || [])];
  if (gaps.length) {
    parts.push(`
      <section class="section"><h2 class="section-title">Not known</h2>
        <ul class="rows">${gaps.map((g) => `<li>${esc(g.detail)}</li>`).join("")}</ul>
      </section>`);
  }
  parts.push(sourceList(report.sources));
  return parts.join("");
}

function party(p) {
  if (!p) return "—";
  const label = p.implementation_label || p.label;
  const tags = (p.third_party_tags || [])
    .map((t) => `<span class="tag ${p.flagged_as_scam ? "is-warn" : ""}" title="Label from the explorer, not on-chain data">${esc(t)}</span>`)
    .join("");
  const proxy = p.implementation && p.label ? `<span class="sub">via ${esc(p.label)} proxy</span>` : "";
  const note = p.note ? `<span class="sub">${esc(p.note)}</span>` : "";
  return `${addressLink(p.address, label)}${proxy}${note}${tags ? `<div>${tags}</div>` : ""}`;
}

function factList(facts) {
  const rows = [
    ["From", party(facts.sender)],
    [facts.kind === "contract_creation" ? "Created" : "To", facts.created_contract ? addressLink(facts.created_contract) : party(facts.target)],
  ];
  if (facts.call) {
    const fn = facts.call.function
      ? `<code title="${esc(facts.call.signature)}">${esc(facts.call.function)}</code>`
      : `<code>${esc(facts.call.selector)}</code><span class="sub">Function not decoded</span>`;
    rows.push(["Function", fn]);
  }
  rows.push(["Value", esc(facts.value.formatted)]);
  if (facts.fee) rows.push(["Fee", esc(facts.fee.formatted)]);
  if (facts.gas_used != null) {
    const pct = facts.gas_limit ? ` <span class="sub">${Math.round((facts.gas_used / facts.gas_limit) * 100)}% of the ${facts.gas_limit.toLocaleString("en-US")} limit</span>` : "";
    rows.push(["Gas used", `${facts.gas_used.toLocaleString("en-US")}${pct}`]);
  }
  if (facts.nonce != null) rows.push(["Nonce", esc(facts.nonce)]);
  return `<dl class="facts">${rows.map(([k, v]) => `<dt>${k}</dt><dd>${v}</dd>`).join("")}</dl>`;
}

function diagnosisCard(report) {
  const d = report.diagnosis;
  const failure = report.facts.failure;
  const revert = failure?.revert;
  const reason = revert?.message || (revert?.name ? `${revert.name}()` : null);
  const site = (report.grounding?.snippets || []).find((s) => s.kind === "revert_site");
  const list = (label, items) =>
    items?.length ? `<div class="diag-label">${label}</div><ul class="diag-list">${items.map((i) => `<li>${esc(i)}</li>`).join("")}</ul>` : "";
  const checks = (d.state_checks || []).map((c) => `${c.description}: ${c.result} (${c.note})`);
  return `
    <section class="section card ${report.facts.status === "failed" ? "is-failed" : ""}">
      <h2 class="section-title">Diagnosis</h2>
      <p class="diag-meta">${esc(CATEGORY_LABELS[d.category] || d.category)} · <span title="${esc(CONFIDENCE_HINTS[d.confidence] || "")}">${esc(d.confidence)} confidence</span></p>
      ${reason ? `<div class="diag-label">Revert reason</div><p class="diag-meta"><code>${esc(reason)}</code></p>` : ""}
      ${site ? codeBlock(site) : ""}
      ${list("Likely causes", d.likely_causes)}
      ${list("Next steps", d.next_steps)}
      ${list("Current on-chain state", checks)}
      ${list("Evidence", d.evidence)}
    </section>`;
}

function codeBlock(snippet) {
  const hit = Number((snippet.url.match(/#L(\d+)/) || [])[1]);
  // Only the failing line and its immediate code neighbours; comments around it add noise.
  const picked = snippet.code
    .split("\n")
    .map((line, i) => [snippet.start_line + i, line])
    .filter(([n, line]) => !hit || n === hit || (Math.abs(n - hit) <= 1 && !/^\s*(\/\/|\*|\/\*)/.test(line)));
  const indent = Math.min(...picked.filter(([, l]) => l.trim()).map(([, l]) => l.match(/^\s*/)[0].length));
  const body = picked
    .map(([n, line]) => [n, line.slice(Number.isFinite(indent) ? indent : 0)])
    .map(([n, line]) => `<span class="ln ${n === hit ? "is-hit" : ""}" data-n="${n}">${esc(line) || " "}</span>`)
    .join("");
  const file = snippet.path.split("/").pop();
  return `
    <div class="diag-label">Check that failed</div>
    <pre class="codeblock">${body}</pre>
    <p class="code-caption"><a class="ext" href="${esc(snippet.url)}" target="_blank" rel="noopener">${esc(file)} line ${hit || snippet.start_line}</a> · ${esc(snippet.repository)}@${esc(snippet.commit.slice(0, 7))}${snippet.matched_by === "selector only" ? " · matched by selector only" : ""}</p>`;
}

function transfers(facts) {
  const rows = facts.transfers.map((t) => {
    const what = t.amount ? esc(t.amount.formatted) : t.token_id != null ? `${esc(t.token_label || "NFT")} #${esc(t.token_id)}` : esc(t.standard);
    return `<li>${what}<div class="muted">${addressLink(t.sender)} → ${addressLink(t.recipient)}</div></li>`;
  });
  return `<section class="section"><h2 class="section-title">Transfers</h2><ul class="rows">${rows.join("")}</ul></section>`;
}

function events(facts) {
  const rows = facts.events.map(
    (e) => `<li><code>${esc(e.name || (e.raw_topics?.[0] ? short(e.raw_topics[0]) : "Unknown event"))}</code><div class="muted">${addressLink(e.contract, e.contract_label)}</div></li>`,
  );
  return `<section class="section"><h2 class="section-title">Events</h2><ul class="rows">${rows.join("")}</ul></section>`;
}

function securityNotes(notes) {
  const rows = notes.map((n) => {
    const titleHtml = n.url ? `<a class="ext" href="${esc(n.url)}" target="_blank" rel="noopener">${esc(n.title)}</a>` : esc(n.title);
    return `<li>${titleHtml}<div class="muted">${esc(n.detail)}</div></li>`;
  });
  return `<section class="section"><h2 class="section-title">Worth checking</h2><ul class="rows">${rows.join("")}</ul></section>`;
}

const KIND_LABELS = { explorer: "Explorer", rpc: "RPC node", abi: "Verified contract", repository: "Source code" };

function sourceList(sources) {
  const rows = sources.map(
    (s) => `<li data-sid="${s.id}"><span class="sid">${esc(s.id.slice(1))}</span><span><a href="${esc(s.url)}" target="_blank" rel="noopener">${esc(s.title)}</a><span class="kind">${esc(KIND_LABELS[s.kind] || s.kind)}</span></span></li>`,
  );
  return `<section class="section" id="sources"><h2 class="section-title">Sources</h2><ol class="sources">${rows.join("")}</ol></section>`;
}

/* ---------- chat ---------- */

function suggestions(facts) {
  return facts.status === "failed"
    ? ["Is it safe to send it again?", "Which check in the contract failed?", "Did I lose any money?"]
    : ["What exactly did this transaction do?", "Who paid the fee, and how much?", "Is anything here risky?"];
}

function renderChat(analysis, sources) {
  const chat = $("#chat");
  const report = analysis.report;
  const usable = report && (analysis.llm || state.llm) && !(analysis.phase === "done" && !report.answer);
  chat.hidden = !usable;
  if (!usable) return;

  const thread = analysis.questions.map((q) => {
    let body;
    if (q.status === "done") body = answerBlock(q.answer, sources);
    else if (q.status === "failed") body = `<div class="notice is-error">${esc(q.error)}</div>`;
    else if (q.status === "queued") body = `<p class="thinking"><span class="dot"></span>Waiting for the explanation to finish</p>`;
    else body = `<p class="thinking"><span class="dot"></span>Thinking <span data-timer="q-${analysis.id}-${q.id}" data-elapsed="${q.elapsed_ms || 0}"></span></p>`;
    return `<article class="qa"><p class="qa-q">${esc(q.question)}</p>${body}</article>`;
  });
  region("thread", thread.join(""));

  const suggest = analysis.questions.length
    ? ""
    : `<div class="suggestions">${suggestions(report.facts).map((s) => `<button class="chip" type="button" data-ask="${esc(s)}">${esc(s)}</button>`).join("")}</div>`;
  region("suggest", suggest);
}

/* ---------- trace ---------- */

function traceSummary(analysis) {
  const count = analysis.trace.reduce((n, seg) => n + seg.events.length, 0);
  const busy = isBusy(analysis);
  return `Trace <span class="trace-count">${count} steps · ${busy ? "running" : duration(analysis.elapsed_ms)}</span>`;
}

function traceBody(analysis) {
  if (!analysis.trace.length) return '<p class="trace-segment">No steps recorded yet.</p>';
  return analysis.trace
    .map((segment) => {
      const rows = segment.events.map((e) => {
        const d = e.details || {};
        const status = d.error ? `<span class="bad">${esc(d.error)}</span>` : d.status != null ? esc(d.status) : "";
        const took = d.duration_ms != null ? duration(d.duration_ms) : "";
        let what = d.url || e.message;
        if (e.event === "llm_completion") what = `${d.provider}/${d.model} · ${d.input_tokens ?? "?"} tokens in, ${d.output_tokens ?? "?"} out`;
        if (e.event === "repo_fetch") what = `${d.repository} (git fetch)`;
        return `<tr><td class="num">+${duration(e.at_ms)}</td><td class="ev">${esc(e.event)}</td><td>${status}</td><td class="num">${took}</td><td class="msg">${esc(what)}</td></tr>`;
      });
      return `<p class="trace-segment">${esc(segment.label)}</p><table>${rows.join("")}</table>`;
    })
    .join("");
}

/* ---------- timers and events ---------- */

function tick() {
  for (const el of document.querySelectorAll("[data-timer]")) {
    const key = el.dataset.timer;
    if (!state.starts.has(key)) state.starts.set(key, Date.now() - Number(el.dataset.elapsed || 0));
    el.textContent = clock(Date.now() - state.starts.get(key));
  }
}
setInterval(tick, 1000);

function setHot(sid, on) {
  for (const el of document.querySelectorAll(`[data-sid="${sid}"]`)) el.classList.toggle("is-hot", on);
}

document.addEventListener("mouseover", (event) => {
  const el = event.target.closest("[data-sid]");
  if (el) setHot(el.dataset.sid, true);
});
document.addEventListener("mouseout", (event) => {
  const el = event.target.closest("[data-sid]");
  if (el) setHot(el.dataset.sid, false);
});

document.addEventListener("click", async (event) => {
  const chip = event.target.closest("[data-ask]");
  if (chip) {
    ask(chip.dataset.ask);
    return;
  }
  const copy = event.target.closest("[data-copy]");
  if (copy) {
    try {
      await navigator.clipboard.writeText(copy.dataset.copy);
      copy.innerHTML = ICON_CHECK;
      setTimeout(() => (copy.innerHTML = ICON_COPY), 1200);
    } catch {
      /* clipboard unavailable (insecure context); nothing to do */
    }
  }
});

els.form.addEventListener("submit", (event) => {
  event.preventDefault();
  start(els.hash.value.trim(), els.network.value);
});

els.hash.addEventListener("input", () => (els.error.textContent = ""));

/* ---------- boot ---------- */

(async () => {
  try {
    await loadNetworks();
  } catch (error) {
    els.error.textContent = `The local API is not responding: ${error.message}`;
    return;
  }
  const params = new URLSearchParams(location.search);
  const tx = params.get("tx");
  const network = params.get("network");
  if (network && state.networks.has(network)) els.network.value = network;
  if (tx) {
    els.hash.value = tx;
    start(tx.trim(), els.network.value);
  } else {
    els.hash.focus();
  }
})();
