import { STRINGS, translate } from "./i18n.js";

const POLL_MS = 800;
const HASH_RE = /^0x[0-9a-fA-F]{64}$/;
const STAGES = ["facts", "diagnosis", "grounding", "explanation"];
const HISTORY_KEY = "anychain.history";
const LANG_KEY = "anychain.lang";
const EASE_OUT = "cubic-bezier(0.23, 1, 0.32, 1)";
const reduceMotion = matchMedia("(prefers-reduced-motion: reduce)");

const $ = (selector, root = document) => root.querySelector(selector);
const byId = (id) => document.getElementById(id);

const els = {
  topbar: byId("topbar"),
  main: byId("main"),
  form: byId("form"),
  hash: byId("hash"),
  network: byId("network"),
  submit: byId("submit"),
  error: byId("form-error"),
  result: byId("result"),
  model: byId("model"),
  navNew: byId("nav-new"),
  historyBtn: byId("history-btn"),
  history: byId("history"),
  lang: $(".lang"),
  networkBtn: byId("network-btn"),
  networkLabel: byId("network-label"),
  networkList: byId("network-list"),
};

const state = {
  lang: "en",
  networks: new Map(),
  llm: null,
  analysis: null,
  timer: null,
  starts: new Map(), // timer key -> client timestamp when that step started
  quiet: false, // re-render without entrance motion (language switch)
};

const t = (key, ...args) => {
  const value = STRINGS[state.lang][key] ?? STRINGS.en[key];
  return typeof value === "function" ? value(...args) : value;
};
const tr = (text) => translate(text, state.lang);

/* ---------- small helpers ---------- */

const esc = (value) =>
  String(value ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c]);

const short = (hex) => (hex && hex.length > 14 ? `${hex.slice(0, 6)}…${hex.slice(-4)}` : hex || "");

function duration(ms) {
  if (ms == null) return "";
  if (ms < 1000) return `${Math.round(ms)} ms`;
  const s = ms / 1000;
  if (s < 60) return `${s.toFixed(1)} s`;
  return clock(ms);
}

function clock(ms) {
  const s = Math.max(0, Math.floor(ms / 1000));
  return `${Math.floor(s / 60)}:${String(s % 60).padStart(2, "0")}`;
}

function since(timestamp) {
  const minutes = Math.round((Date.now() - timestamp) / 60000);
  const format = new Intl.RelativeTimeFormat(state.lang, { numeric: "auto" });
  if (minutes < 60) return format.format(-minutes, "minute");
  if (minutes < 60 * 24) return format.format(-Math.round(minutes / 60), "hour");
  return format.format(-Math.round(minutes / 1440), "day");
}

function explorer() {
  return state.networks.get(state.analysis?.network)?.explorer || "";
}

function addressLink(address, label) {
  if (!address) return "—";
  const text = label
    ? `${esc(label)} <span class="addr">${esc(short(address))}</span>`
    : `<span class="addr">${esc(short(address))}</span>`;
  const base = explorer();
  return base
    ? `<a href="${esc(base)}/address/${esc(address)}" target="_blank" rel="noopener" title="${esc(address)}">${text}</a>`
    : `<span title="${esc(address)}">${text}</span>`;
}

const ICON_COPY = '<svg viewBox="0 0 16 16" aria-hidden="true"><rect x="5" y="5" width="8.5" height="8.5" rx="2"/><path d="M3 10.5V4a1.5 1.5 0 011.5-1.5H10"/></svg>';
const ICON_CHECK = '<svg viewBox="0 0 16 16" aria-hidden="true"><path d="M3 8.5l3.2 3L13 4.5"/></svg>';

/* ---------- motion ---------- */

// Content that arrives (facts, answers) fades up in a short stagger instead of popping in.
function reveal(nodes, { delay = 0, step = 45, max = 10, distance = 8 } = {}) {
  if (state.quiet) return;
  let index = 0;
  for (const node of nodes) {
    if (!(node instanceof HTMLElement) || node.hidden) continue;
    const frames = reduceMotion.matches
      ? [{ opacity: 0 }, { opacity: 1 }]
      : [
          { opacity: 0, transform: `translateY(${distance}px)`, filter: "blur(2px)" },
          { opacity: 1, transform: "none", filter: "blur(0)" },
        ];
    node.animate(frames, {
      duration: reduceMotion.matches ? 200 : 340,
      delay: delay + Math.min(index, max) * step,
      easing: EASE_OUT,
      fill: "backwards",
    });
    index += 1;
  }
}

function fadeOut(el) {
  if (state.quiet || reduceMotion.matches || !el.childElementCount) return Promise.resolve();
  return el.animate([{ opacity: 1 }, { opacity: 0 }], { duration: 140, easing: "ease-out", fill: "forwards" })
    .finished.then((anim) => anim.cancel())
    .catch(() => {});
}

function viewTransition(update) {
  if (!document.startViewTransition || reduceMotion.matches) {
    update();
    return Promise.resolve();
  }
  return document.startViewTransition(update).finished.catch(() => {});
}

// Replace a region's content. A change of kind (skeleton -> data, progress -> answer) animates.
async function put(id, kind, html, revealTargets = (el) => el.children) {
  const el = byId(id);
  if (!el) return;
  if (el.dataset.kind === kind && el.dataset.html === html) return;
  const changedKind = el.dataset.kind !== kind;
  el.dataset.kind = kind;
  el.dataset.html = html;
  if (changedKind && el.dataset.animated) await fadeOut(el);
  if (el.dataset.html !== html) return; // a newer update arrived while fading
  el.innerHTML = html;
  if (changedKind) {
    el.dataset.animated = "1";
    reveal(revealTargets(el));
  }
}

/* ---------- markdown (the LLM answer) ---------- */

function inline(text, sources) {
  let html = esc(text);
  html = html.replace(/`([^`]+)`/g, "<code>$1</code>");
  html = html.replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>");
  html = html.replace(/\[(S\d+)\]/g, (match, id) => {
    const source = sources.get(id);
    if (!source) return `<span class="cite" title="${esc(t("unknownSource"))}">${esc(id.slice(1))}</span>`;
    return `<a class="cite" data-sid="${id}" href="${esc(source.url)}" target="_blank" rel="noopener" title="${esc(tr(source.title))}">${esc(id.slice(1))}</a>`;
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
    const heading = line.match(/^#{1,4}\s+(.*)$/);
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
    } else if (heading || (boldHead && !paragraph.length)) {
      flushParagraph();
      flushList();
      const title = (heading ? heading[1] : boldHead[1]).replace(/\*\*/g, "").replace(/:$/, "");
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
  const response = await fetch(path, { headers: { "Content-Type": "application/json" }, ...options });
  const body = await response.json().catch(() => ({}));
  if (!response.ok) {
    const detail = Array.isArray(body.detail) ? body.detail.map((d) => d.msg).join("; ") : body.detail;
    const error = new Error(detail || `Request failed (${response.status})`);
    error.status = response.status;
    throw error;
  }
  return body;
}

async function loadNetworks() {
  const data = await api("/api/networks");
  state.llm = data.llm;
  for (const network of data.networks) state.networks.set(network.id, network);
  els.network.innerHTML = data.networks.map((n) => `<option value="${esc(n.id)}">${esc(n.name)}</option>`).join("");
  renderNetworkList();
  setNetwork(data.default || data.networks[0]?.id);
  renderModel();
}

function renderModel() {
  els.model.hidden = false;
  els.model.classList.toggle("is-off", !state.llm);
  els.model.textContent = state.llm ? state.llm.model : t("noModel");
  els.model.title = state.llm ? t("modelTitle", state.llm.provider, state.llm.model) : "";
}

/* ---------- flow ---------- */

async function start(hash, network, { mode = null } = {}) {
  els.error.textContent = "";
  if (!HASH_RE.test(hash)) {
    els.error.textContent = t("badHash");
    els.hash.focus();
    return;
  }
  closeHistory();
  els.hash.value = hash;
  setNetwork(network);
  els.submit.disabled = true;
  els.submit.classList.add("is-loading");
  stopPolling();
  state.analysis = { id: null, network, tx_hash: hash, phase: "analyzing", questions: [], trace: [] };
  const mount = () => {
    els.main.classList.remove("is-empty");
    els.navNew.hidden = false;
    mountResult();
    render(state.analysis);
  };
  if (els.main.classList.contains("is-empty")) {
    await viewTransition(mount);
  } else {
    await fadeOut(els.result);
    mount();
    reveal([byId("r-head"), $(".report", els.result)]);
  }
  window.scrollTo({ top: 0, behavior: reduceMotion.matches ? "auto" : "smooth" });
  try {
    const analysis = await api("/api/analyses", {
      method: "POST",
      // A chosen mode skips the triage (it is one of its questions); otherwise ask first.
      body: JSON.stringify({ tx_hash: hash, network, language: state.lang, mode: mode || "support", triage: !mode && Boolean(state.llm) }),
    });
    setUrl(hash, network);
    show(analysis);
  } catch (error) {
    show({ ...state.analysis, phase: "failed", error: error.message });
  } finally {
    els.submit.disabled = false;
    els.submit.classList.remove("is-loading");
  }
}

async function reopen(entry) {
  closeHistory();
  try {
    const analysis = await api(`/api/analyses/${entry.id}`);
    els.hash.value = analysis.tx_hash;
    setNetwork(analysis.network);
    const mount = () => {
      els.main.classList.remove("is-empty");
      els.navNew.hidden = false;
      mountResult();
    };
    if (els.main.classList.contains("is-empty")) await viewTransition(mount);
    else {
      await fadeOut(els.result);
      mount();
    }
    setUrl(analysis.tx_hash, analysis.network);
    show(analysis);
  } catch (error) {
    start(entry.tx, entry.network);
  }
}

function goHome() {
  closeHistory();
  stopPolling();
  state.analysis = null;
  history.replaceState(null, "", "/");
  viewTransition(() => {
    els.result.hidden = true;
    els.result.innerHTML = "";
    els.main.classList.add("is-empty");
    els.navNew.hidden = true;
    els.hash.value = "";
    els.error.textContent = "";
  }).then(() => els.hash.focus());
}

function setUrl(hash, network) {
  const url = new URL(location.href);
  url.searchParams.set("tx", hash);
  url.searchParams.set("network", network);
  history.replaceState(null, "", url);
}

async function ask(question) {
  const analysis = state.analysis;
  if (!analysis?.id || !question.trim()) return;
  byId("ask-note").textContent = "";
  try {
    show(await api(`/api/analyses/${analysis.id}/questions`, { method: "POST", body: JSON.stringify({ question }) }));
  } catch (error) {
    byId("ask-note").textContent = error.message;
  }
}

function isBusy(analysis) {
  return (
    ["analyzing", "explaining"].includes(analysis.phase) ||
    analysis.questions.some((q) => q.status === "queued" || q.status === "running")
  );
}

function stopPolling() {
  clearTimeout(state.timer);
  state.timer = null;
}

function show(analysis) {
  state.analysis = analysis;
  render(analysis);
  remember(analysis);
  stopPolling();
  if (analysis.id && isBusy(analysis)) state.timer = setTimeout(poll, POLL_MS);
}

async function poll() {
  const current = state.analysis;
  if (!current?.id) return;
  try {
    const next = await api(`/api/analyses/${current.id}`);
    if (state.analysis?.id === next.id) show(next);
  } catch {
    state.timer = setTimeout(poll, POLL_MS * 3);
  }
}

/* ---------- result skeleton ---------- */

function mountResult() {
  els.result.hidden = false;
  els.result.innerHTML = `
    <div id="r-head"></div>
    <div id="r-failure"></div>
    <div class="report">
      <div class="col-main">
        <section class="diag" id="r-diag" hidden></section>
        <section aria-labelledby="explanation-title">
          <h2 class="section-title" id="explanation-title" data-i18n="explanation">${esc(t("explanation"))}</h2>
          <div id="r-explanation"></div>
        </section>
        <section class="chat" id="chat" hidden>
          <div id="r-thread"></div>
          <div id="r-suggest"></div>
          <form class="ask" id="ask-form">
            <label class="visually-hidden" for="ask-input" data-i18n="askLabel">${esc(t("askLabel"))}</label>
            <input id="ask-input" type="text" autocomplete="off" maxlength="2000" data-i18n-placeholder="askLabel" placeholder="${esc(t("askLabel"))}">
            <button class="btn btn-primary" type="submit"><span data-i18n="ask">${esc(t("ask"))}</span></button>
          </form>
          <p class="ask-note" id="ask-note" role="alert"></p>
        </section>
      </div>
      <aside class="aside" id="r-side" aria-label="${esc(t("details"))}"></aside>
    </div>
    <details class="trace">
      <summary id="r-trace-summary"></summary>
      <div class="trace-body" id="r-trace"></div>
    </details>`;
  byId("ask-form").addEventListener("submit", (event) => {
    event.preventDefault();
    const input = byId("ask-input");
    const question = input.value.trim();
    if (!question) return;
    input.value = "";
    ask(question);
  });
}

/* ---------- rendering ---------- */

function render(analysis) {
  if (!byId("r-head")) mountResult();
  const report = $(".report", els.result);
  const sources = new Map((analysis.report?.sources || []).map((s) => [s.id, s]));

  if (analysis.phase === "failed") {
    put("r-head", "none", "");
    report.hidden = true;
    put("r-failure", "failure", failureBox(analysis));
    renderTrace(analysis);
    return;
  }
  report.hidden = false;
  put("r-failure", "none", "");

  const data = analysis.report;
  put("r-head", data ? "head" : "pending", data ? head(data) : headPending(analysis));
  renderDiagnosis(data);
  renderExplanation(analysis, sources);
  put("r-side", data ? "side" : "skeleton", data ? side(data) : skeleton(9), (el) => el.children);
  renderChat(analysis, sources);
  renderTrace(analysis);
  tick();
}

function failureBox(analysis) {
  return `
    <div class="failure-box">
      <h2>${esc(t("couldNotAnalyze"))}</h2>
      <p>${esc(analysis.error)}</p>
      <button class="btn btn-quiet btn-small" type="button" data-action="retry">${esc(t("tryAgain"))}</button>
    </div>`;
}

function skeleton(lines, title = false) {
  const spans = Array.from({ length: lines }, (_, i) => (i === 3 ? '<span class="sk-gap"></span>' : "<span></span>"));
  return `<div class="skeleton" aria-hidden="true">${title ? '<span class="sk-title"></span>' : ""}${spans.join("")}</div>`;
}

function headPending(analysis) {
  const network = state.networks.get(analysis.network);
  return `
    <div class="tx-head">
      <div class="tx-head-row">
        <span class="status is-pending">${esc(t("reading"))}</span>
        <span class="tx-hash">${esc(short(analysis.tx_hash))}</span>
      </div>
      <h1 class="tx-title">${esc(t("readingOn", network?.name || analysis.network))}</h1>
      <ul class="tx-meta"><li>&nbsp;</li></ul>
    </div>`;
}

function title(facts, diagnosis) {
  if (facts.status === "failed" && diagnosis) return tr(diagnosis.headline);
  if (facts.kind === "native_transfer") {
    const key = facts.status === "pending" ? "titleSending" : "titleSent";
    return t(key, facts.value.formatted, short(facts.target?.address));
  }
  if (facts.kind === "contract_creation") return t("titleDeployed");
  const contract = facts.target?.implementation_label || facts.target?.label || short(facts.target?.address);
  return facts.call?.function ? t("titleCalled", facts.call.function, contract) : t("titleUnknownFn", contract);
}

function head(report) {
  const facts = report.facts;
  const failed = facts.status === "failed";
  const ok = facts.status === "success";
  const txLink = report.sources.find((s) => s.kind === "explorer")?.url;
  const time = facts.timestamp ? new Date(facts.timestamp).toLocaleString(state.lang === "pt" ? "pt-BR" : "en-US") : null;
  const meta = [
    [t("network"), facts.network],
    facts.block_number != null ? [t("block"), facts.block_number.toLocaleString(state.lang === "pt" ? "pt-BR" : "en-US")] : null,
    time ? [t("time"), time] : null,
    facts.fee ? [t("fee"), tr(facts.fee.formatted) + (facts.fee_partial ? ` (${t("feePartial")})` : "")] : null,
  ].filter(Boolean);
  return `
    <div class="tx-head">
      <div class="tx-head-row">
        <span class="status ${failed ? "is-failed" : ok ? "is-success" : ""}">${esc(failed ? t("failed") : ok ? t("succeeded") : facts.status)}</span>
        <span class="tx-hash" title="${esc(facts.hash)}">${esc(short(facts.hash))}</span>
        <button class="copy" type="button" data-copy="${esc(facts.hash)}" aria-label="${esc(t("copyHash"))}">${ICON_COPY}</button>
        ${txLink ? `<a class="ext" href="${esc(txLink)}" target="_blank" rel="noopener">${esc(t("viewExplorer"))}</a>` : ""}
      </div>
      <h1 class="tx-title">${esc(title(facts, report.diagnosis))}</h1>
      <ul class="tx-meta">${meta.map(([k, v]) => `<li>${esc(k)}<b>${esc(v)}</b></li>`).join("")}</ul>
    </div>`;
}

/* Diagnosis: the deterministic answer to "why did it fail", shown first. */

function renderDiagnosis(report) {
  const el = byId("r-diag");
  const d = report?.diagnosis;
  el.hidden = !d;
  if (!d) return;
  put("r-diag", "diag", diagnosis(report));
}

function diagnosis(report) {
  const d = report.diagnosis;
  const revert = report.facts.failure?.revert;
  const reason = revert?.message || (revert?.name ? `${revert.name}()` : null);
  const sites = (report.grounding?.snippets || []).filter((s) => s.kind === "revert_site");
  const site = sites.find((s) => !s.candidate) || sites[0];
  const list = (label, items) =>
    items?.length ? `<div><p class="diag-label">${esc(label)}</p><ul class="diag-list">${items.map((i) => `<li>${esc(tr(i))}</li>`).join("")}</ul></div>` : "";
  const checks = (d.state_checks || []).map(stateCheck);
  const level = t("confidenceLevels")[d.confidence] || d.confidence;
  return `
    <div class="diag-top">
      <h2 class="section-title">${esc(t("diagnosis"))}</h2>
      <p class="diag-meta">${esc(t("categories")[d.category] || d.category)} · <span title="${esc(t("confidenceHints")[d.confidence] || "")}">${esc(t("confidence", level))}</span></p>
    </div>
    ${reason ? `<p class="diag-reason">${esc(t("revertReason"))}: <code>${esc(reason)}</code></p>` : ""}
    ${site ? codeBlock(site) : ""}
    <div class="diag-cols">
      ${list(t("likelyCauses"), d.likely_causes)}
      ${list(t("nextSteps"), d.next_steps)}
    </div>
    ${checks.length ? `<div class="diag-cols">${list(t("currentState"), checks)}</div>` : ""}
    ${d.evidence?.length ? `<details class="more"><summary>${esc(t("evidence"))} (${d.evidence.length})</summary><ul class="diag-list">${d.evidence.map((e) => `<li>${esc(tr(e))}</li>`).join("")}</ul></details>` : ""}`;
}

/* Built from the structured fields so the sentence follows the page language. */
function stateCheck(c) {
  if (!c.kind) return `${c.description}: ${c.result} (${c.note})`;
  const role = (r) => t("roles")[r] || r;
  const who = `${role(c.account_role)} ${short(c.account)}`;
  const subject = c.kind === "allowance"
    ? t("checkAllowance", who, `${role(c.spender_role)} ${short(c.spender)}`)
    : t("checkBalance", who, c.asset);
  const verdict = c.needed == null ? "" : ` (${t(c.enough ? "checkEnough" : "checkNotEnough", c.needed)})`;
  return `${subject}: ${c.value}${verdict}. ${t("checkLatest")}`;
}

function codeBlock(snippet) {
  const hit = snippet.line ?? Number((snippet.url.match(/#L(\d+)/) || [])[1]);
  // Only the failing line and its immediate code neighbours; comments around it add noise.
  const picked = snippet.code
    .split("\n")
    .map((line, i) => [snippet.start_line + i, line])
    .filter(([n, line]) => !hit || n === hit || (Math.abs(n - hit) <= 1 && !/^\s*(\/\/|\*|\/\*)/.test(line)));
  const indent = Math.min(...picked.filter(([, l]) => l.trim()).map(([, l]) => l.match(/^\s*/)[0].length));
  const body = picked
    .map(([n, line]) => `<span class="ln ${n === hit ? "is-hit" : ""}" data-n="${n}">${esc(line.slice(Number.isFinite(indent) ? indent : 0)) || " "}</span>`)
    .join("");
  const file = snippet.path.split("/").pop();
  return `
    <p class="diag-label" style="margin-top:20px">${esc(t(snippet.candidate ? "candidateCheck" : "failedCheck"))}</p>
    <pre class="codeblock">${body}</pre>
    <p class="code-caption"><a class="ext" href="${esc(snippet.url)}" target="_blank" rel="noopener">${esc(t("line", file, hit || snippet.start_line))}</a> · ${snippet.origin === "verified_source" ? esc(t("verifiedSource", short(snippet.repository))) : `${esc(snippet.repository)}@${esc(snippet.commit.slice(0, 7))}`}${snippet.candidate ? ` · ${esc(t("candidateHint"))}` : ""}</p>`;
}

/* Explanation: progress while the model writes, then the answer. */

function stageTimes(analysis) {
  const events = analysis.trace?.[0]?.events || [];
  const marks = events.filter((e) => e.event === "stage").map((e) => [e.details.stage, e.at_ms]);
  const ready = events.find((e) => e.event === "facts_ready")?.at_ms;
  const times = new Map();
  marks.forEach(([stage, at], i) => {
    const end = marks[i + 1]?.[1] ?? (stage === "grounding" ? ready : undefined);
    times.set(stage, { at, took: end != null ? end - at : null });
  });
  return times;
}

const STEP_ICON = '<span class="step-icon" aria-hidden="true"><svg viewBox="0 0 18 18"><circle class="ring" cx="9" cy="9" r="7"/><path class="check" d="M5 9.5l2.6 2.4L13 6.5"/></svg></span>';

function renderExplanation(analysis, sources) {
  const report = analysis.report;
  if (analysis.phase === "triage" && report) {
    put("r-explanation", "triage", triageCard(report), (el) => el.querySelectorAll(".triage > *"));
    return;
  }
  const waiting = analysis.phase === "analyzing" || (analysis.phase === "explaining" && !report?.answer);
  if (waiting) {
    renderProgress(analysis);
    return;
  }
  if (report?.answer) {
    put("r-explanation", "answer", answerBlock(report.answer, sources, analysis), (el) => [...$(".answer", el).children, ...[...el.children].slice(1)]);
    return;
  }
  const reason = report?.llm_error || t("llmNoAnswer");
  put("r-explanation", "off", `<p class="lead">${esc(t("noAi"))}</p><div class="notice">${esc(t("aiUnavailable", reason))}</div>`);
}

const TRIAGE_KEY = "anychain.triage";
let lastTriage = {};
try {
  lastTriage = JSON.parse(localStorage.getItem(TRIAGE_KEY) || "{}");
} catch {
  /* storage unavailable: start with nothing selected */
}

function triageCard(report) {
  const questions = report.triage.map(
    (q) => `
      <div class="triage-q" data-question="${esc(q.id)}" role="radiogroup" aria-label="${esc(tr(q.question))}">
        <p class="diag-label">${esc(tr(q.question))}</p>
        <div class="suggestions">${q.options
          .map((o) => `<button class="chip" type="button" role="radio" aria-checked="${lastTriage[q.id] === o.id}" data-triage="${esc(o.id)}">${esc(tr(o.label))}</button>`)
          .join("")}</div>
      </div>`,
  );
  return `
    <div class="triage">
      <h3 class="triage-title">${esc(t("triageTitle"))}</h3>
      ${questions.join("")}
      <div class="triage-actions">
        <button class="btn btn-primary btn-small" type="button" data-action="triage-go">${esc(t("triageGo"))}</button>
        <button class="btn btn-quiet btn-small" type="button" data-action="triage-skip">${esc(t("triageSkip"))}</button>
      </div>
    </div>`;
}

async function submitTriage(skip) {
  const analysis = state.analysis;
  if (!analysis?.id) return;
  const answers = {};
  if (!skip) {
    for (const group of document.querySelectorAll("[data-question]")) {
      const chosen = group.querySelector('[aria-checked="true"]');
      if (chosen) answers[group.dataset.question] = chosen.dataset.triage;
    }
  }
  if (!skip) {
    lastTriage = answers;
    try {
      localStorage.setItem(TRIAGE_KEY, JSON.stringify(answers));
    } catch {
      /* the next card simply starts empty */
    }
  }
  for (const button of document.querySelectorAll(".triage-actions .btn")) button.disabled = true;
  try {
    show(await api(`/api/analyses/${analysis.id}/triage`, { method: "POST", body: JSON.stringify({ answers }) }));
  } catch (error) {
    show(await api(`/api/analyses/${analysis.id}`));
  }
}

function renderProgress(analysis) {
  const el = byId("r-explanation");
  if (el.dataset.kind !== "progress") {
    el.dataset.kind = "progress";
    el.dataset.html = "";
    el.innerHTML = `
      <ol class="progress">${STAGES.map((key) => `<li data-stage="${key}">${STEP_ICON}<span class="label"></span><span class="time"></span></li>`).join("")}</ol>
      <p class="progress-note" hidden></p>`;
    reveal($(".progress", el).children, { step: 40 });
  }
  const times = stageTimes(analysis);
  const current = analysis.phase === "explaining" ? "explanation" : [...times.keys()].pop() || "facts";
  const currentIndex = STAGES.indexOf(current);
  const llm = analysis.llm || state.llm;
  for (const row of el.querySelectorAll("[data-stage]")) {
    const key = row.dataset.stage;
    const index = STAGES.indexOf(key);
    row.classList.toggle("is-done", index < currentIndex);
    row.classList.toggle("is-active", index === currentIndex);
    const label = t("stages")[key];
    $(".label", row).textContent = key === "explanation" && llm ? t("withModel", label, llm.model) : label;
    const time = $(".time", row);
    if (index < currentIndex) {
      time.removeAttribute("data-timer");
      time.textContent = duration(times.get(key)?.took);
    } else if (index === currentIndex) {
      const timerKey = `stage-${analysis.id}-${key}`;
      const elapsed = key === "explanation" ? analysis.phase_elapsed_ms : (analysis.elapsed_ms ?? 0) - (times.get(key)?.at || 0);
      if (analysis.id) startTimer(timerKey, elapsed);
      time.dataset.timer = timerKey;
    } else {
      time.removeAttribute("data-timer");
      time.textContent = "";
    }
  }
  const note = $(".progress-note", el);
  const showNote = llm?.provider === "ollama" && analysis.phase === "explaining";
  note.textContent = t("waitNote");
  if (showNote && note.hidden) {
    note.hidden = false;
    reveal([note]);
  } else if (!showNote) note.hidden = true;
}

function answerBlock(answer, sources, analysis) {
  const warnings = answer.check?.warnings || [];
  const cited = answer.check?.citations || [];
  const meta = [
    `${esc(answer.provider)}/${esc(answer.model)}`,
    answer.duration_ms ? duration(answer.duration_ms) : null,
    cited.length ? esc(t("citesSources", cited.map((id) => id.slice(1)).join(", "))) : null,
  ].filter(Boolean);
  const otherLanguage = analysis && analysis.language && analysis.language !== state.lang;
  const modes = t("modeNames");
  if (analysis?.mode) meta.unshift(esc(modes[analysis.mode] || analysis.mode));
  const switchMode = analysis?.mode
    ? `<div class="mode-switch"><span>${esc(t("explainAs"))}</span>${Object.keys(modes)
        .filter((m) => m !== analysis.mode)
        .map((m) => `<button class="chip chip-small" type="button" data-action="mode" data-mode="${m}">${esc(modes[m])}</button>`)
        .join("")}</div>`
    : "";
  // Sentences that state facts without a source id are marked in place, so the reader sees
  // which statements are not tied to the evidence.
  let html = markdown(answer.text, sources);
  for (const sentence of answer.check?.uncited_sentences || []) {
    const plain = esc(sentence);
    if (html.includes(plain)) html = html.replace(plain, `<span class="uncited" title="${esc(t("uncitedHint"))}">${plain}</span>`);
  }
  return `
    <div class="answer">${html}</div>
    ${warnings.map((w) => `<div class="notice">${esc(tr(w))}</div>`).join("")}
    <p class="answer-checked">${esc(t("answerChecked"))}</p>
    <div class="answer-foot">${meta.map((m) => `<span>${m}</span>`).join("")}${
      otherLanguage ? `<button class="btn btn-quiet btn-small" type="button" data-action="reexplain">${esc(t("reExplain"))}</button>` : ""
    }</div>
    ${switchMode}`;
}

/* Aside: verifiable details and sources, visually apart from the prose. */

function side(report) {
  const facts = report.facts;
  const parts = [`<section class="section"><h2 class="section-title">${esc(t("details"))}</h2>${factList(facts)}</section>`];
  if (facts.transfers.length) parts.push(transfers(facts));
  if (facts.events.length) parts.push(events(facts));
  if (report.gas_notes?.length) parts.push(gasNotes(report.gas_notes));
  if (facts.related?.length) parts.push(relatedList(facts));
  const notes = report.grounding?.security_notes || [];
  if (notes.length) parts.push(securityNotes(notes));
  const gaps = [...facts.gaps, ...(report.diagnosis?.gaps || []), ...(report.grounding?.gaps || [])];
  if (gaps.length) {
    parts.push(`<section class="section"><h2 class="section-title">${esc(t("notKnown"))}</h2><ul class="rows">${gaps.map((g) => `<li>${esc(tr(g.detail))}</li>`).join("")}</ul></section>`);
  }
  parts.push(sourceList(report.sources));
  return parts.join("");
}

function party(p) {
  if (!p) return "—";
  const label = p.implementation_label || p.label;
  const tags = (p.third_party_tags || [])
    .map((tag) => `<span class="tag ${p.flagged_as_scam ? "is-warn" : ""}" title="${esc(t("tagTitle"))}">${esc(tag)}</span>`)
    .join("");
  const proxy = p.implementation && p.label ? `<span class="sub">${esc(t("viaProxy", p.label))}</span>` : "";
  const note = p.note ? `<span class="sub">${esc(tr(p.note))}</span>` : "";
  return `${addressLink(p.address, label)}${proxy}${note}${tags ? `<div class="tags">${tags}</div>` : ""}`;
}

function factList(facts) {
  const locale = state.lang === "pt" ? "pt-BR" : "en-US";
  const rows = [
    [t("from"), party(facts.sender)],
    [facts.kind === "contract_creation" ? t("created") : t("to"), facts.created_contract ? addressLink(facts.created_contract) : party(facts.target)],
  ];
  if (facts.call) {
    rows.push([
      t("fn"),
      facts.call.function
        ? `<code title="${esc(facts.call.signature)}">${esc(facts.call.function)}</code>`
        : `<code>${esc(facts.call.selector)}</code><span class="sub">${esc(t("notDecoded"))}</span>`,
    ]);
  }
  const valueNote = { returned: "valueReturned", not_settled: "valueNotSettled" }[facts.value_outcome];
  rows.push([t("value"), esc(facts.value.formatted) + (valueNote ? `<span class="sub">${esc(t(valueNote))}</span>` : "")]);
  if (facts.fee) rows.push([t("fee"), esc(tr(facts.fee.formatted)) + (facts.fee_partial ? `<span class="sub">${esc(t("feePartialHint"))}</span>` : "")]);
  if (facts.gas_used != null) {
    const pct = facts.gas_limit
      ? `<span class="sub">${esc(t("gasOfLimit", Math.round((facts.gas_used / facts.gas_limit) * 100), facts.gas_limit.toLocaleString(locale)))}</span>`
      : "";
    rows.push([t("gasUsed"), `${facts.gas_used.toLocaleString(locale)}${pct}`]);
  }
  if (facts.nonce != null) rows.push([t("nonce"), esc(facts.nonce)]);
  return `<dl class="facts">${rows.map(([k, v]) => `<dt>${esc(k)}</dt><dd>${v}</dd>`).join("")}</dl>`;
}

function transfers(facts) {
  const rows = facts.transfers.map((x) => {
    const what = x.amount ? esc(x.amount.formatted) : x.token_id != null ? `${esc(x.token_label || "NFT")} #${esc(x.token_id)}` : esc(x.standard);
    return `<li>${what}<div class="muted">${addressLink(x.sender)} → ${addressLink(x.recipient)}</div></li>`;
  });
  return `<section class="section"><h2 class="section-title">${esc(t("transfers"))}</h2><ul class="rows">${rows.join("")}</ul></section>`;
}

function events(facts) {
  const rows = facts.events.map(
    (e) => `<li><code>${esc(e.name || (e.raw_topics?.[0] ? short(e.raw_topics[0]) : t("unknownEvent")))}</code><div class="muted">${addressLink(e.contract, e.contract_label)}</div></li>`,
  );
  return `<section class="section"><h2 class="section-title">${esc(t("events"))}</h2><ul class="rows">${rows.join("")}</ul></section>`;
}

function gasNotes(notes) {
  const audience = t("gasAudience");
  const rows = notes.map(
    (n) => `<li>${esc(tr(n.title))}<div class="muted">${esc(tr(n.detail))}</div><div class="kind">${esc(audience[n.audience] || n.audience)}</div></li>`,
  );
  return `<section class="section"><h2 class="section-title">${esc(t("gas"))}</h2><ul class="rows">${rows.join("")}</ul></section>`;
}

function apart(seconds) {
  if (seconds == null) return "";
  const sign = seconds < 0 ? "−" : "+";
  const abs = Math.abs(seconds);
  return abs < 90 ? `${sign}${abs} s` : `${sign}${Math.round(abs / 60)} min`;
}

function relatedTags(r) {
  if (!r.same_method) return "";
  const tags = [t("sameMethod")];
  if (r.same_arguments === true) tags.push(t("sameArgs"));
  if (r.same_arguments === false) tags.push(t("diffArgs"));
  const title = r.differing_arguments?.length ? ` title="${esc(r.differing_arguments.join(", "))}"` : "";
  return tags.map((tag) => ` <span class="tag"${title}>${esc(tag)}</span>`).join("");
}

function relatedList(facts) {
  const status = t("txStatus");
  const current = `<li class="related-current"><span class="related">
      <span class="dot ${facts.status === "failed" ? "is-failed" : "is-success"}"></span>
      <span class="related-main">${esc(t("thisTx"))}</span>
      <span class="related-meta">${esc(t("nonce"))} ${esc(facts.nonce)}</span>
    </span></li>`;
  let placed = false;
  const rows = facts.related.flatMap((r) => {
    const before = !placed && r.position === "after" ? [current] : [];
    if (before.length) placed = true;
    const dot = r.status === "failed" ? "is-failed" : r.status === "success" ? "is-success" : "";
    return [...before, `<li>
      <button class="related" type="button" data-action="related" data-hash="${esc(r.hash)}" title="${esc(r.hash)}">
        <span class="dot ${dot}" aria-label="${esc(status[r.status] || r.status)}"></span>
        <span class="related-main"><code>${esc(r.method || "transfer")}</code>${relatedTags(r)}</span>
        <span class="related-meta">${esc(t("nonce"))} ${esc(r.nonce)} · ${esc(apart(r.seconds_apart))}${r.to_label ? ` · ${esc(r.to_label)}` : ""}</span>
      </button>
    </li>`];
  });
  if (!placed) rows.push(current);
  return `<section class="section"><h2 class="section-title">${esc(t("related"))}</h2><ul class="related-list">${rows.join("")}</ul></section>`;
}

function securityNotes(notes) {
  const rows = notes.map((n) => {
    const heading = n.url ? `<a class="ext" href="${esc(n.url)}" target="_blank" rel="noopener">${esc(tr(n.title))}</a>` : esc(tr(n.title));
    return `<li>${heading}<div class="muted">${esc(tr(n.detail))}</div></li>`;
  });
  return `<section class="section"><h2 class="section-title">${esc(t("worthChecking"))}</h2><ul class="rows">${rows.join("")}</ul></section>`;
}

function sourceList(sources) {
  const kinds = t("sourceKinds");
  const rows = sources.map(
    (s) => `<li data-sid="${s.id}"><span class="sid">${esc(s.id.slice(1))}</span><span><a href="${esc(s.url)}" target="_blank" rel="noopener">${esc(tr(s.title))}</a><span class="kind">${esc(kinds[s.kind] || s.kind)}</span>${s.candidate ? `<span class="kind" title="${esc(t("candidateHint"))}">${esc(t("candidate"))}</span>` : ""}</span></li>`,
  );
  return `<section class="section" id="sources"><h2 class="section-title">${esc(t("sources"))}</h2><ol class="sources">${rows.join("")}</ol></section>`;
}

/* ---------- chat ---------- */

function renderChat(analysis, sources) {
  const chat = byId("chat");
  const report = analysis.report;
  const usable = Boolean(
    report && (analysis.llm || state.llm) && analysis.phase !== "triage" && !(analysis.phase === "done" && !report.answer),
  );
  if (usable && chat.hidden) {
    chat.hidden = false;
    reveal([chat]);
  } else if (!usable) chat.hidden = true;
  if (!usable) return;

  const thread = byId("r-thread");
  for (const q of analysis.questions) {
    let item = thread.querySelector(`[data-q="${q.id}"]`);
    if (!item) {
      item = document.createElement("article");
      item.className = "qa";
      item.dataset.q = q.id;
      item.innerHTML = `<p class="qa-q"></p><div class="qa-body"></div>`;
      $(".qa-q", item).textContent = q.question;
      thread.append(item);
      reveal([item]);
    }
    const body = $(".qa-body", item);
    if (body.dataset.status === q.status) continue;
    body.dataset.status = q.status;
    if (q.status === "done") {
      body.innerHTML = answerBlock(q.answer, sources);
      reveal([...$(".answer", body).children, ...[...body.children].slice(1)]);
    } else if (q.status === "failed") {
      body.innerHTML = `<div class="notice is-error">${esc(q.error)}</div>`;
      reveal(body.children);
    } else {
      const key = `q-${analysis.id}-${q.id}`;
      if (q.status === "running") startTimer(key, q.elapsed_ms || 0);
      const label = q.status === "queued" ? t("waitingExplanation") : t("thinking");
      body.innerHTML = `<p class="thinking"><span class="dots"><i></i><i></i><i></i></span>${esc(label)}${q.status === "running" ? ` <span class="mono" data-timer="${key}"></span>` : ""}</p>`;
    }
  }

  const chips = analysis.questions.length ? [] : report.facts.status === "failed" ? t("suggestFailed") : t("suggestOk");
  put("r-suggest", chips.length ? "chips" : "none", chips.length ? `<div class="suggestions">${chips.map((s) => `<button class="chip" type="button" data-ask="${esc(s)}">${esc(s)}</button>`).join("")}</div>` : "", (el) => el.firstElementChild?.children || []);
}

/* ---------- trace ---------- */

function renderTrace(analysis) {
  const trace = analysis.trace || [];
  const count = trace.reduce((n, seg) => n + seg.events.length, 0);
  const status = isBusy(analysis) ? t("running") : duration(analysis.elapsed_ms);
  const summary = byId("r-trace-summary");
  const summaryHtml = `${esc(t("trace"))} <span class="trace-count">${esc(t("traceSteps", count))}${status ? ` · ${esc(status)}` : ""}</span>`;
  if (summary.innerHTML !== summaryHtml) summary.innerHTML = summaryHtml;

  const body = trace.length
    ? trace
        .map((segment) => {
          const rows = segment.events.map((e) => {
            const d = e.details || {};
            const result = d.error ? `<span class="bad">${esc(d.error)}</span>` : d.status != null ? esc(d.status) : "";
            let what = d.url || e.message;
            if (e.event === "llm_completion") what = `${d.provider}/${d.model} · ${d.input_tokens ?? "?"} tokens in, ${d.output_tokens ?? "?"} out`;
            if (e.event === "repo_fetch") what = `${d.repository} (git fetch)`;
            return `<tr><td class="num">+${duration(e.at_ms)}</td><td class="ev">${esc(e.event)}</td><td>${result}</td><td class="num">${d.duration_ms != null ? duration(d.duration_ms) : ""}</td><td class="msg">${esc(what)}</td></tr>`;
          });
          return `<p class="trace-segment">${esc(t("segment", segment.label))}</p><table>${rows.join("")}</table>`;
        })
        .join("")
    : `<p class="trace-segment">${esc(t("noSteps"))}</p>`;
  const el = byId("r-trace");
  if (el.dataset.html !== body) {
    el.dataset.html = body;
    el.innerHTML = body;
  }
}

/* ---------- network picker ---------- */

function setNetwork(id) {
  if (!id || !state.networks.has(id)) return;
  els.network.value = id;
  els.networkLabel.textContent = state.networks.get(id).name;
  for (const option of els.networkList.querySelectorAll("[data-network]")) {
    option.setAttribute("aria-selected", String(option.dataset.network === id));
  }
}

function renderNetworkList() {
  const check = '<svg class="net-check" viewBox="0 0 16 16" aria-hidden="true"><path d="M3.5 8.5l3 3 6-7"/></svg>';
  els.networkList.innerHTML = [...state.networks.values()]
    .map((n) => {
      const host = n.explorer.replace(/^https?:\/\//, "");
      return `<button class="net-option" type="button" role="option" data-network="${esc(n.id)}" aria-selected="${n.id === els.network.value}">
        <span class="net-name">${esc(n.name)}</span>
        <span class="net-meta">${esc(t("chain", n.chain_id, host))}</span>${check}
      </button>`;
    })
    .join("");
}

function openNetworks() {
  closeHistory();
  els.networkList.classList.add("is-open");
  els.networkBtn.setAttribute("aria-expanded", "true");
  const selected = els.networkList.querySelector('[aria-selected="true"]') || els.networkList.querySelector("[data-network]");
  selected?.focus({ preventScroll: true });
}

function closeNetworks() {
  els.networkList.classList.remove("is-open");
  els.networkBtn.setAttribute("aria-expanded", "false");
}

/* ---------- history ---------- */

function loadHistory() {
  try {
    return JSON.parse(localStorage.getItem(HISTORY_KEY) || "[]");
  } catch {
    return [];
  }
}

function remember(analysis) {
  const report = analysis.report;
  if (!analysis.id || !report) return;
  const entry = {
    id: analysis.id,
    tx: analysis.tx_hash,
    network: analysis.network,
    status: report.facts.status,
    title: report.facts.status === "failed" && report.diagnosis ? report.diagnosis.headline : null,
    fn: report.facts.call?.function || null,
    at: Date.now(),
  };
  const list = loadHistory().filter((e) => e.tx !== entry.tx || e.network !== entry.network);
  list.unshift(entry);
  try {
    localStorage.setItem(HISTORY_KEY, JSON.stringify(list.slice(0, 8)));
  } catch {
    /* storage unavailable: history is a convenience only */
  }
}

function renderHistory() {
  const list = loadHistory();
  if (!list.length) {
    els.history.innerHTML = `<p class="history-empty">${esc(t("historyEmpty"))}</p>`;
    return;
  }
  els.history.innerHTML = list
    .map((e, i) => {
      const label = e.title ? tr(e.title) : e.fn ? `${e.fn}()` : short(e.tx);
      const network = state.networks.get(e.network)?.name || e.network;
      return `<button class="history-item" type="button" role="menuitem" data-history="${i}">
        <span class="dot ${e.status === "failed" ? "is-failed" : e.status === "success" ? "is-success" : ""}"></span>
        <span class="history-title">${esc(label)}</span>
        <span class="history-meta">${esc(short(e.tx))} · ${esc(network)} · ${esc(since(e.at))}</span>
      </button>`;
    })
    .join("");
}

function openHistory() {
  closeNetworks();
  renderHistory();
  els.history.classList.add("is-open");
  els.historyBtn.setAttribute("aria-expanded", "true");
  els.history.querySelector("button")?.focus({ preventScroll: true });
}

function closeHistory() {
  els.history.classList.remove("is-open");
  els.historyBtn.setAttribute("aria-expanded", "false");
}

/* ---------- language ---------- */

function applyStaticText() {
  document.documentElement.lang = state.lang === "pt" ? "pt-BR" : "en";
  for (const el of document.querySelectorAll("[data-i18n]")) el.textContent = t(el.dataset.i18n);
  for (const el of document.querySelectorAll("[data-i18n-placeholder]")) el.placeholder = t(el.dataset.i18nPlaceholder);
  for (const el of document.querySelectorAll("[data-i18n-aria]")) el.setAttribute("aria-label", t(el.dataset.i18nAria));
  els.lang.setAttribute("aria-checked", String(state.lang === "pt"));
  if (state.networks.size) renderNetworkList();
  if (state.networks.size) renderModel();
}

function setLang(lang) {
  if (lang === state.lang) return;
  state.lang = lang;
  try {
    localStorage.setItem(LANG_KEY, lang);
  } catch {
    /* ignore */
  }
  applyStaticText();
  if (state.analysis && byId("r-head")) {
    // Same content in the other language: swap the text without replaying entrance motion.
    state.quiet = true;
    for (const id of ["r-head", "r-failure", "r-diag", "r-explanation", "r-side", "r-suggest"]) {
      const el = byId(id);
      if (el) el.dataset.kind = "";
    }
    byId("r-thread").innerHTML = "";
    render(state.analysis);
    state.quiet = false;
  }
}

/* ---------- timers and events ---------- */

function startTimer(key, elapsedMs) {
  if (!state.starts.has(key)) state.starts.set(key, Date.now() - Number(elapsedMs || 0));
}

function tick() {
  for (const el of document.querySelectorAll("[data-timer]")) {
    const startedAt = state.starts.get(el.dataset.timer);
    if (startedAt != null) el.textContent = clock(Date.now() - startedAt);
  }
}
setInterval(tick, 1000);

function setHot(sid, on) {
  for (const el of document.querySelectorAll(`[data-sid="${sid}"]`)) el.classList.toggle("is-hot", on);
}

document.addEventListener("mouseover", (event) => {
  const el = event.target.closest?.("[data-sid]");
  if (el) setHot(el.dataset.sid, true);
});
document.addEventListener("mouseout", (event) => {
  const el = event.target.closest?.("[data-sid]");
  if (el) setHot(el.dataset.sid, false);
});

document.addEventListener("click", async (event) => {
  const target = event.target;
  if (!target.closest(".menu")) closeHistory();
  if (!target.closest(".netpick")) closeNetworks();

  const action = target.closest("[data-action]")?.dataset.action;
  if (action === "home" || action === "new") {
    event.preventDefault();
    goHome();
    return;
  }
  if (action === "retry" || action === "reexplain") {
    const a = state.analysis;
    if (a) start(a.tx_hash, a.network, { mode: a.mode || "support" });
    return;
  }
  if (action === "mode") {
    const a = state.analysis;
    if (a) start(a.tx_hash, a.network, { mode: target.closest("[data-mode]").dataset.mode });
    return;
  }
  if (action === "related") {
    const a = state.analysis;
    if (a) start(target.closest("[data-hash]").dataset.hash, a.network);
    return;
  }
  const pick = target.closest("[data-triage]");
  if (pick) {
    const group = pick.closest("[data-question]");
    for (const chip of group.querySelectorAll("[data-triage]")) chip.setAttribute("aria-checked", String(chip === pick));
    return;
  }
  if (action === "triage-go" || action === "triage-skip") {
    submitTriage(action === "triage-skip");
    return;
  }
  if (action === "lang") {
    setLang(state.lang === "pt" ? "en" : "pt");
    return;
  }
  const option = target.closest("[data-network]");
  if (option) {
    setNetwork(option.dataset.network);
    closeNetworks();
    els.networkBtn.focus();
    return;
  }
  const item = target.closest("[data-history]");
  if (item) {
    reopen(loadHistory()[Number(item.dataset.history)]);
    return;
  }
  const chip = target.closest("[data-ask]");
  if (chip) {
    ask(chip.dataset.ask);
    return;
  }
  const copy = target.closest("[data-copy]");
  if (copy) {
    try {
      await navigator.clipboard.writeText(copy.dataset.copy);
      copy.innerHTML = ICON_CHECK;
      setTimeout(() => (copy.innerHTML = ICON_COPY), 1200);
    } catch {
      /* clipboard unavailable */
    }
  }
});

els.historyBtn.addEventListener("click", () => {
  if (els.history.classList.contains("is-open")) closeHistory();
  else openHistory();
});

document.addEventListener("keydown", (event) => {
  if (event.key === "Escape" && els.history.classList.contains("is-open")) {
    closeHistory();
    els.historyBtn.focus();
  }
  if (event.key === "Escape" && els.networkList.classList.contains("is-open")) {
    closeNetworks();
    els.networkBtn.focus();
  }
});

els.networkBtn.addEventListener("click", () => {
  if (els.networkList.classList.contains("is-open")) closeNetworks();
  else openNetworks();
});
els.networkBtn.addEventListener("keydown", (event) => {
  if (event.key === "ArrowDown" || event.key === "ArrowUp") {
    event.preventDefault();
    openNetworks();
  }
});
els.networkList.addEventListener("keydown", (event) => {
  const options = [...els.networkList.querySelectorAll("[data-network]")];
  const index = options.indexOf(document.activeElement);
  if (event.key === "ArrowDown" || event.key === "ArrowUp") {
    event.preventDefault();
    const next = (index + (event.key === "ArrowDown" ? 1 : -1) + options.length) % options.length;
    options[next]?.focus();
  } else if (event.key === "Tab") {
    closeNetworks();
  }
});

addEventListener("scroll", () => els.topbar.classList.toggle("is-scrolled", scrollY > 4), { passive: true });

els.form.addEventListener("submit", (event) => {
  event.preventDefault();
  start(els.hash.value.trim(), els.network.value);
});
els.hash.addEventListener("input", () => (els.error.textContent = ""));

/* ---------- boot ---------- */

(async () => {
  let saved = null;
  try {
    saved = localStorage.getItem(LANG_KEY);
  } catch {
    /* ignore */
  }
  state.lang = saved || (navigator.language?.toLowerCase().startsWith("pt") ? "pt" : "en");
  applyStaticText();
  try {
    await loadNetworks();
  } catch (error) {
    els.error.textContent = t("apiDown", error.message);
    return;
  }
  const params = new URLSearchParams(location.search);
  const tx = params.get("tx");
  const network = params.get("network");
  if (network && state.networks.has(network)) setNetwork(network);
  if (tx) {
    // Reuse the analysis from this browser's history when the server still has it.
    const known = loadHistory().find((e) => e.tx === tx.trim() && e.network === els.network.value);
    if (known) reopen(known);
    else start(tx.trim(), els.network.value);
  }
  else els.hash.focus();
})();
