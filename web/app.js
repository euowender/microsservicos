"use strict";
/* microsservicos · console de operações (modelo UX/UI)
   Simulação fiel ao backend: eventos, retries com backoff, circuit breaker
   em 3 estados, fila de erros (DLQ) e retomada do pedido. Dados fictícios. */

/* ================= Estado ================= */
const SERVICES = [
  { id: "gateway",      name: "Gateway",      role: "porta de entrada",   baseMs: 38,  action: "recebeu e roteou o pedido" },
  { id: "pedidos",      name: "Pedidos",      role: "cria e confirma",    baseMs: 64,  action: "validou e criou o pedido" },
  { id: "pagamentos",   name: "Pagamentos",   role: "Pix e cartão",       baseMs: 122, action: "aprovou o pagamento via Pix" },
  { id: "estoque",      name: "Estoque",      role: "reserva itens",      baseMs: 52,  action: "reservou os itens" },
  { id: "notificacoes", name: "Notificações", role: "avisa o cliente",    baseMs: 47,  action: "avisou o cliente da confirmação" },
];
const CLIENTS = ["Fernanda A.", "Marina S.", "Carlos T.", "Ana Paula R.", "João M.", "Beatriz L.", "Rafael D.", "Luiza C."];
const PRODUCTS = [
  { name: "Camiseta azul", price: 74.90 }, { name: "Caneca de cerâmica", price: 58.20 },
  { name: "Livro de algoritmos", price: 129.90 }, { name: "Teclado mecânico", price: 312.00 },
  { name: "Hub USB-C", price: 189.90 },
];

const state = {
  services: {},           // id -> {down, breaker:'closed'|'open'|'half', fails, downSince, queue}
  orders: [],             // pedidos
  events: [],             // eventos (mais novo primeiro)
  dlq: [],                // itens da fila de erros
  focusedOrderId: null,
  nextOrder: 1044,
  eventSeq: 0,
  ordersToday: 129,
  ordersLastHour: 13,
  paused: false,
  pausedCount: 0,
  filter: "all",
  search: "",
  buckets: [],            // eventos por janela de 10s (sparkline)
  durations: [],          // durações de etapas (p95)
  peakPerMin: 410,
  lastFocus: null,
};

SERVICES.forEach((s) => {
  state.services[s.id] = { down: false, breaker: "closed", fails: 0, downSince: null, queue: 0, lastMs: s.baseMs };
});

/* ================= Utilidades ================= */
const $ = (sel) => document.querySelector(sel);
const now = () => Date.now();
const fmtBRL = (v) => v.toLocaleString("pt-BR", { style: "currency", currency: "BRL" });
const pad = (n) => String(n).padStart(2, "0");
function clockStr(ts) { const d = new Date(ts); return `${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`; }
function relTime(ts) {
  const s = Math.max(0, Math.floor((now() - ts) / 1000));
  if (s < 5) return "agora";
  if (s < 60) return `há ${s} s`;
  const m = Math.floor(s / 60);
  if (m < 60) return `há ${m} min`;
  return `há ${Math.floor(m / 60)} h`;
}
function durationStr(ms) {
  const s = Math.floor(ms / 1000);
  if (s < 60) return `${s} s`;
  const m = Math.floor(s / 60);
  return `${m} min ${pad(s % 60)} s`;
}
function corrId(orderId) { return `corr-${(orderId * 7919 % 65535).toString(16).padStart(4, "0")}-${orderId}`; }
function esc(t) { return String(t).replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c])); }
function serviceName(id) { return SERVICES.find((s) => s.id === id).name; }

/* Marcador de estado: forma + glifo além da cor (círculo ✓, triângulo !, octógono ×, anel pulsante) */
function stateMarker(kind, extra = "") {
  const glyph = { ok: "✓", warn: "!", err: "×", run: "" }[kind] || "";
  return `<span class="state-marker ${kind} ${extra}" aria-hidden="true">${glyph}</span>`;
}

function toast(msg, kind) {
  const el = document.createElement("div");
  el.className = "toast" + (kind ? " " + kind : "");
  el.textContent = msg;
  $("#toasts").appendChild(el);
  setTimeout(() => el.remove(), 4200);
}

/* ================= Eventos ================= */
function emit(type, desc, opts = {}) {
  const ev = {
    id: ++state.eventSeq,
    type, desc,
    orderId: opts.orderId || null,
    service: opts.service || null,
    kind: opts.kind || "info",           // info | ok | warn | err
    problem: !!opts.problem,
    ts: now(),
    corr: opts.orderId ? corrId(opts.orderId) : `corr-sys-${state.eventSeq}`,
    attempts: opts.attempts || 1,
    payload: opts.payload || null,
    history: opts.history || [{ ts: now(), text: "evento publicado no barramento" }],
  };
  state.events.unshift(ev);
  if (state.events.length > 220) state.events.length = 220;
  if (state.paused) { state.pausedCount++; renderPausedNote(); }
  renderEvents();
  return ev;
}

/* ================= Pedidos ================= */
function newOrder() {
  const id = state.nextOrder++;
  const client = CLIENTS[Math.floor(Math.random() * CLIENTS.length)];
  const product = PRODUCTS[Math.floor(Math.random() * PRODUCTS.length)];
  const order = {
    id, client, total: product.price, product: product.name,
    status: "running",            // running | done | stuck | cancelled
    stepIndex: 0,                 // próxima etapa a executar
    steps: SERVICES.map((s) => ({ service: s.id, state: "pending", ms: null, at: null, note: null })),
    createdAt: now(),
    retry: null,                  // {attempt, nextAt}
    stuckService: null,
  };
  state.orders.unshift(order);
  if (state.orders.length > 14) state.orders.length = 14;
  state.focusedOrderId = id;
  state.ordersToday++;
  state.ordersLastHour++;
  emit("pedido.criado", `pedido #${id} entrou pelo gateway`, { orderId: id, service: "gateway",
    payload: { pedido_id: id, cliente: client, produto: product.name, total_centavos: Math.round(product.price * 100), moeda: "BRL" } });
  runStep(order);
  renderAll();
  return order;
}

function runStep(order) {
  if (order.status !== "running") return;
  const step = order.steps[order.stepIndex];
  if (!step) { completeOrder(order); return; }
  const svc = state.services[step.service];
  step.state = "active";
  renderJourney(); renderOrders();

  const attempt = (order.retry ? order.retry.attempt : 0) + 1;
  const willFail = svc.down || svc.breaker === "open";

  setTimeout(() => {
    if (order.status !== "running") return;
    if (willFail) {
      svc.fails++;
      if (svc.fails >= 3 && svc.breaker === "closed") {
        svc.breaker = "open";
        emit("protecao.abriu", `proteção de ${serviceName(step.service).toLowerCase()} abriu após falhas seguidas: tráfego desviado para a fila`,
          { orderId: order.id, service: step.service, kind: "warn", problem: true });
      }
      if (attempt < 3) {
        const backoff = attempt * 1200;
        order.retry = { attempt, nextAt: now() + backoff };
        step.note = `tentativa ${attempt} de 3 falhou`;
        emit("evento.tentativa", `${step.service}: tentativa ${attempt} de 3 para o pedido #${order.id} falhou, nova tentativa em ${(backoff / 1000).toFixed(1).replace(".", ",")} s`,
          { orderId: order.id, service: step.service, kind: "warn", problem: true, attempts: attempt });
        renderJourney(); renderTopology();
        setTimeout(() => { order.retry = { attempt, nextAt: null }; runStep(order); }, backoff);
      } else {
        sendToDlq(order, step, attempt);
      }
      return;
    }
    // sucesso
    const ms = Math.round(SERVICES[order.stepIndex].baseMs * (0.7 + Math.random() * 0.7));
    step.state = "done"; step.ms = ms; step.at = now(); step.note = null;
    svc.lastMs = ms; svc.fails = 0;
    if (svc.breaker === "half") {
      svc.breaker = "closed";
      emit("protecao.fechou", `proteção de ${serviceName(step.service).toLowerCase()} fechou: serviço respondendo normalmente`,
        { service: step.service, kind: "ok" });
      toast(`${serviceName(step.service)} recuperado e respondendo normalmente.`, "ok");
    }
    state.durations.push(ms);
    if (state.durations.length > 120) state.durations.shift();
    order.retry = null;
    const svcDef = SERVICES[order.stepIndex];
    const typeMap = { gateway: "pedido.recebido", pedidos: "pedido.validado", pagamentos: "pagamento.aprovado", estoque: "estoque.reservado", notificacoes: "notificacao.enviada" };
    emit(typeMap[step.service], `pedido #${order.id}: ${svcDef.action}`, { orderId: order.id, service: step.service, kind: "ok",
      payload: { pedido_id: order.id, servico: step.service, duracao_ms: ms, correlation_id: corrId(order.id) } });
    order.stepIndex++;
    renderJourney(); renderOrders(); renderTopology(); renderMetrics();
    runStep(order);
  }, 420 + Math.random() * 380);
}

function completeOrder(order) {
  order.status = "done";
  emit("pedido.concluido", `pedido #${order.id} concluído: atravessou os cinco serviços`, { orderId: order.id, kind: "ok" });
  toast(`Pedido #${order.id} concluído.`, "ok");
  renderAll();
}

function sendToDlq(order, step, attempts) {
  step.state = "failed";
  step.note = `${serviceName(step.service).toLowerCase()} fora do ar`;
  order.status = "stuck";
  order.stuckService = step.service;
  order.retry = null;
  const reason = state.services[step.service].breaker === "open"
    ? `${serviceName(step.service).toLowerCase()} fora do ar, proteção aberta`
    : `${serviceName(step.service).toLowerCase()} não respondeu após ${attempts} tentativas`;
  const item = {
    id: `dlq-${order.id}-${step.service}`,
    orderId: order.id, service: step.service,
    eventType: { pagamentos: "pagamento.cobranca", estoque: "estoque.reserva", notificacoes: "notificacao.envio", pedidos: "pedido.validacao", gateway: "pedido.recebimento" }[step.service],
    reason, attempts, since: now(),
    payload: { pedido_id: order.id, servico: step.service, tentativas: attempts, correlation_id: corrId(order.id) },
  };
  state.dlq.unshift(item);
  emit("evento.dlq", `${item.eventType} do pedido #${order.id} foi para a fila de erros após ${attempts} tentativas`,
    { orderId: order.id, service: step.service, kind: "err", problem: true, attempts,
      payload: item.payload,
      history: [
        { ts: now() - 4000, text: "evento publicado no barramento" },
        { ts: now() - 2600, text: "tentativa 1 falhou (serviço não respondeu)" },
        { ts: now() - 1200, text: "tentativa 2 falhou (serviço não respondeu)" },
        { ts: now(), text: "tentativa 3 falhou: enviado para a fila de erros (DLQ)" },
      ] });
  renderAll();
}

/* ================= Ações do operador ================= */
function setServiceDown(id, down) {
  const svc = state.services[id];
  svc.down = down;
  if (down) {
    svc.downSince = now();
    emit("servico.caiu", `${serviceName(id).toLowerCase()} parou de responder`, { service: id, kind: "err", problem: true });
    toast(`${serviceName(id)} fora do ar. O restante do sistema continua operando.`, "err");
  } else {
    svc.downSince = null;
    svc.fails = 0;
    if (svc.breaker === "open") {
      svc.breaker = "half";
      emit("protecao.testando", `proteção de ${serviceName(id).toLowerCase()} em teste: enviando uma chamada de verificação`, { service: id, kind: "warn" });
      setTimeout(() => {
        if (!state.services[id].down && state.services[id].breaker === "half") {
          state.services[id].breaker = "closed";
          emit("protecao.fechou", `proteção de ${serviceName(id).toLowerCase()} fechou: serviço respondendo normalmente`, { service: id, kind: "ok" });
          toast(`${serviceName(id)} recuperado.`, "ok");
          renderAll();
        }
      }, 1600);
    } else {
      emit("servico.recuperado", `${serviceName(id).toLowerCase()} voltou a responder`, { service: id, kind: "ok" });
      toast(`${serviceName(id)} recuperado.`, "ok");
    }
  }
  renderAll();
}

function resendDlq(itemId) {
  const idx = state.dlq.findIndex((d) => d.id === itemId);
  if (idx < 0) return;
  const item = state.dlq[idx];
  const order = state.orders.find((o) => o.id === item.orderId);
  state.dlq.splice(idx, 1);
  emit("dlq.reenviado", `${item.eventType} do pedido #${item.orderId} reenviado da fila de erros`, { orderId: item.orderId, service: item.service, kind: "ok" });
  if (order && order.status === "stuck") {
    order.status = "running";
    order.stuckService = null;
    const step = order.steps[order.stepIndex];
    step.state = "pending"; step.note = null;
    state.focusedOrderId = order.id;
    toast(`Evento reenviado: o pedido #${order.id} retomou de onde parou.`, "ok");
    runStep(order);
  } else {
    toast(`Evento do pedido #${item.orderId} reprocessado com sucesso.`, "ok");
  }
  renderAll();
}

/* ================= Renderização ================= */
function downServices() { return SERVICES.filter((s) => state.services[s.id].down); }
function stuckOrders() { return state.orders.filter((o) => o.status === "stuck"); }
function p95() {
  if (!state.durations.length) return 184;
  const sorted = [...state.durations].sort((a, b) => a - b);
  return sorted[Math.min(sorted.length - 1, Math.floor(sorted.length * 0.95))];
}
function eventsPerMin() {
  const cutoff = now() - 60000;
  return state.events.filter((e) => e.ts > cutoff).length * 6 + 240; // base simulada + eventos reais da sessão
}

function renderVerdict() {
  const down = downServices();
  const stuck = stuckOrders();
  const verdict = $("#verdict");
  const title = $("#verdict-title");
  const detail = $("#verdict-detail");
  const facts = $("#verdict-facts");
  const cta = $("#verdict-cta");
  const hint = $("#verdict-cta-hint");
  const mCta = $("#mobilebar-cta");
  const mStatus = $("#mobilebar-status");

  const setCta = (label, hintText, action) => {
    cta.innerHTML = `${esc(label)} <span aria-hidden="true">→</span>`;
    cta.onclick = action;
    hint.textContent = hintText;
    mCta.innerHTML = `${esc(label)} <span aria-hidden="true">→</span>`;
    mCta.onclick = action;
  };

  if (down.length) {
    verdict.dataset.state = "incident";
    const first = down[0];
    const since = durationStr(now() - state.services[first.id].downSince);
    const downIds = down.map((s) => s.id);
    const affected = state.dlq.filter((d) => downIds.includes(d.service)).length;
    title.innerHTML = `${esc(first.name)} fora do ar <em class="nowrap">há ${since}.</em>`;
    const stillUp = SERVICES.filter((s) => !state.services[s.id].down).map((s) => s.name.toLowerCase());
    detail.textContent = affected > 0
      ? `${affected} ${affected === 1 ? "pedido aguardando" : "pedidos aguardando"} na fila de erros por este incidente, sem perda de dados. ${stillUp.join(", ")} seguem operando normalmente.`
      : `Nenhum pedido foi afetado por este incidente ainda. ${stillUp.join(", ")} seguem operando normalmente.`;
    facts.innerHTML = `
      <li><strong>${stuck.length}</strong> pedido${stuck.length === 1 ? "" : "s"} parado${stuck.length === 1 ? "" : "s"}</li>
      <li><strong>${state.dlq.length}</strong> na fila de erros</li>
      <li><strong>${state.ordersToday}</strong> pedidos hoje</li>
      <li>latência p95 <strong>${p95()} ms</strong></li>`;
    setCta(`Recuperar ${first.name.toLowerCase()}`, "Depois da recuperação, reenvie os eventos da fila de erros para os pedidos retomarem.", () => setServiceDown(first.id, false));
    mStatus.innerHTML = `${stateMarker("err", "pulse")} Incidente ativo`;
    $("#verdict-kicker").textContent = "incidente em andamento";
    return;
  }

  if (state.dlq.length) {
    verdict.dataset.state = "pending";
    title.innerHTML = `Operação normal, <em>com pendências.</em>`;
    detail.textContent = `Os cinco serviços estão saudáveis. ${state.dlq.length} ${state.dlq.length === 1 ? "item aguarda" : "itens aguardam"} reenvio na fila de erros; nenhum pedido novo está sendo afetado.`;
    facts.innerHTML = `
      <li><strong>5</strong> serviços saudáveis</li>
      <li>${stateMarker("warn", "sm")}<strong>${state.dlq.length}</strong> aguardando reenvio</li>
      <li><strong>${state.ordersToday}</strong> pedidos hoje</li>
      <li>latência p95 <strong>${p95()} ms</strong></li>`;
    setCta("Revisar pendências", "Os itens estão em “Precisa de atenção”, com a ação de resolução em cada um.", () => {
      document.getElementById("attention").scrollIntoView({ behavior: "smooth", block: "start" });
    });
    mStatus.innerHTML = `${stateMarker("warn")} Operação normal · ${state.dlq.length} pendência${state.dlq.length > 1 ? "s" : ""}`;
    $("#verdict-kicker").textContent = "atenção";
    return;
  }

  verdict.dataset.state = "ok";
  title.innerHTML = `Tudo operando. <em>Nenhum pedido parado.</em>`;
  detail.textContent = "Os cinco serviços estão saudáveis, a fila de eventos está drenando normalmente e a fila de erros está vazia.";
  facts.innerHTML = `
    <li><strong>5</strong> serviços saudáveis</li>
    <li><strong>${state.ordersToday}</strong> pedidos hoje</li>
    <li><strong>${eventsPerMin()}</strong> eventos por minuto</li>
    <li>latência p95 <strong>${p95()} ms</strong></li>`;
  setCta("Enviar um pedido", "Acompanhe o pedido atravessar os cinco serviços na jornada abaixo.", () => newOrder());
  mStatus.innerHTML = `${stateMarker("ok")} Tudo operando`;
  $("#verdict-kicker").textContent = "estado do sistema";
}

function breakerLabel(svc) {
  if (svc.breaker === "open") return { text: "proteção aberta: tráfego desviado", cls: "open" };
  if (svc.breaker === "half") return { text: "proteção meio-aberta: testando o serviço", cls: "half" };
  return { text: "proteção fechada", cls: "" };
}

function renderTopology() {
  const el = $("#topology");
  el.innerHTML = SERVICES.map((s) => {
    const svc = state.services[s.id];
    const waiting = state.dlq.filter((d) => d.service === s.id).length;
    const degraded = !svc.down && (svc.breaker === "half" || svc.fails > 0);
    const stateText = svc.down ? `Fora do ar há ${durationStr(now() - svc.downSince)}` : degraded ? "Degradado" : "Operando";
    const stateCls = svc.down ? "err" : degraded ? "warn" : "ok";
    const dotGlyph = svc.down ? "×" : degraded ? "!" : "✓";
    const br = breakerLabel(svc);
    const errRate = svc.down ? "100%" : svc.fails ? "12%" : "0,2%";
    return `
    <li class="node ${svc.down ? "is-down" : degraded ? "is-degraded" : ""}">
      <div class="node-head">
        <span class="node-dot" aria-hidden="true">${dotGlyph}</span>
        <div><p class="node-name">${esc(s.name)}</p><p class="node-role">${esc(s.role)}</p></div>
      </div>
      <p class="node-state ${stateCls}">${esc(stateText)}</p>
      <div class="node-metrics">
        <span>latência<b>${svc.down ? "—" : svc.lastMs + " ms"}</b></span>
        <span>erros<b>${errRate}</b></span>
        <span>aguardando<b>${waiting}</b></span>
        <span>fila<b>${svc.down ? "represada" : "drenando"}</b></span>
      </div>
      <span class="node-breaker ${br.cls}">${esc(br.text)}</span>
      ${svc.down
        ? `<button class="btn btn-primary btn-sm" type="button" data-recover="${s.id}">Recuperar ${esc(s.name.toLowerCase())}</button>`
        : `<button class="btn btn-ghost btn-sm" type="button" data-fail="${s.id}">Simular falha</button>`}
    </li>`;
  }).join("");
  el.querySelectorAll("[data-fail]").forEach((b) => b.addEventListener("click", () => setServiceDown(b.dataset.fail, true)));
  el.querySelectorAll("[data-recover]").forEach((b) => b.addEventListener("click", () => setServiceDown(b.dataset.recover, false)));
}

function renderAttention() {
  const list = $("#attention-list");
  const badge = $("#attention-count");
  const items = [];

  downServices().forEach((s) => {
    const affected = state.dlq.filter((d) => d.service === s.id).length;
    items.push({
      severity: "err", since: state.services[s.id].downSince,
      title: `${s.name} está fora do ar`,
      diagnosis: `O serviço parou de responder há ${durationStr(now() - state.services[s.id].downSince)}. A proteção abriu e os eventos para ele estão sendo guardados na fila durável, sem perda.`,
      impact: affected ? `${affected} ${affected === 1 ? "pedido aguarda" : "pedidos aguardam"} este serviço para continuar.` : "Nenhum pedido aguardando este serviço no momento.",
      actions: [{ label: `Recuperar ${s.name.toLowerCase()}`, primary: true, fn: () => setServiceDown(s.id, false) }],
    });
  });

  state.dlq.forEach((d) => {
    const svcDown = state.services[d.service].down;
    const order = state.orders.find((o) => o.id === d.orderId);
    items.push({
      severity: svcDown ? "err" : "warn", since: d.since,
      title: `Pedido #${d.orderId} parado em ${serviceName(d.service).toLowerCase()}`,
      diagnosis: `O evento ${d.eventType} não foi concluído: ${d.reason}. O pedido está seguro na fila de erros (DLQ) e retoma de onde parou após o reenvio.`,
      impact: order ? `${order.client} aguarda a confirmação deste pedido de ${fmtBRL(order.total)}.` : "Cliente aguardando a confirmação do pedido.",
      actions: svcDown
        ? [
            { label: `Recuperar ${serviceName(d.service).toLowerCase()}`, primary: true, fn: () => setServiceDown(d.service, false) },
            { label: "Reenviar evento", disabled: true, note: "disponível após a recuperação do serviço" },
          ]
        : [{ label: "Reenviar evento", primary: true, fn: () => resendDlq(d.id) }],
      dlqId: d.id,
    });
  });

  /* reforço posicional: erros antes de alertas; dentro do nível, o mais antigo primeiro */
  items.sort((a, b) => (a.severity === b.severity ? a.since - b.since : a.severity === "err" ? -1 : 1));

  badge.hidden = items.length === 0;
  badge.textContent = items.length;

  if (!items.length) {
    list.innerHTML = `
      <div class="attention-empty">
        <p class="empty-title">Nada precisa da sua atenção agora</p>
        <p class="empty-text">Nenhum serviço fora do ar, nenhum pedido parado e a fila de erros está vazia. Se algo falhar, o diagnóstico e a ação aparecem aqui.</p>
      </div>`;
    return;
  }

  list.innerHTML = items.map((it, i) => `
    <article class="attention-item ${it.severity === "warn" ? "is-warn" : ""}">
      <div class="attention-top">
        <h3 class="attention-title">${esc(it.title)}</h3>
        <span class="attention-age">${relTime(it.since)}</span>
      </div>
      <p class="attention-diagnosis">${esc(it.diagnosis)}</p>
      <p class="attention-impact">${esc(it.impact)}</p>
      <div class="attention-actions">
        ${it.actions.map((a, j) => `
          <button class="btn ${a.primary ? "btn-primary" : "btn-secondary"} btn-sm" type="button"
            data-att="${i}:${j}" ${a.disabled ? "disabled" : ""}>${esc(a.label)}${a.primary ? ' <span aria-hidden="true">→</span>' : ""}</button>
          ${a.note ? `<span class="action-note">${esc(a.note)}</span>` : ""}`).join("")}
      </div>
    </article>`).join("");

  list.querySelectorAll("[data-att]").forEach((b) => {
    const [i, j] = b.dataset.att.split(":").map(Number);
    b.addEventListener("click", () => items[i].actions[j].fn && items[i].actions[j].fn());
  });
}

function sparkline(values, color) {
  if (values.length < 2) return "";
  const w = 160, h = 26, max = Math.max(...values) * 1.15, min = Math.min(...values) * 0.85;
  const pts = values.map((v, i) => `${(i / (values.length - 1)) * w},${h - ((v - min) / (max - min || 1)) * (h - 4) - 2}`).join(" ");
  return `<svg class="spark" viewBox="0 0 ${w} ${h}" preserveAspectRatio="none" aria-hidden="true"><polyline points="${pts}" fill="none" stroke="${color}" stroke-width="2" stroke-linejoin="round" stroke-linecap="round"/></svg>`;
}

function renderMetrics() {
  const grid = $("#metric-grid");
  const perMin = eventsPerMin();
  state.peakPerMin = Math.max(state.peakPerMin, perMin);
  const oldestDlq = state.dlq.length ? Math.min(...state.dlq.map((d) => d.since)) : null;
  const p = p95();
  const queueWaiting = stuckOrders().length;
  const awaitingRecovery = stuckOrders().some((o) => state.services[o.stuckService].down);
  const buckets = state.buckets.length >= 2 ? state.buckets : [180, 210, 195, 240, 260, 230, 285, 300, 270, 310, 295, 320];
  grid.innerHTML = `
    <div class="metric">
      <p class="metric-label">Pedidos hoje</p>
      <p class="metric-value">${state.ordersToday}</p>
      <p class="metric-context"><span class="good">↑ +${state.ordersLastHour}</span> na última hora</p>
      ${sparkline([62, 70, 66, 78, 84, 80, 92, 98, 94, 106, 114, state.ordersToday], "#155EEF")}
    </div>
    <div class="metric">
      <p class="metric-label">Eventos por minuto</p>
      <p class="metric-value">${perMin}</p>
      <p class="metric-context">pico do dia: ${state.peakPerMin}</p>
      ${sparkline(buckets, "#155EEF")}
    </div>
    <div class="metric">
      <p class="metric-label">Fila de eventos</p>
      <p class="metric-value">${queueWaiting}</p>
      <p class="metric-context">${queueWaiting ? (awaitingRecovery ? `<span class="bad">aguardando recuperação</span>` : `<span class="bad">aguardando reenvio</span>`) : `<span class="good">drenando normalmente</span>`}</p>
    </div>
    <div class="metric">
      <p class="metric-label">Fila de erros (DLQ)</p>
      <p class="metric-value">${state.dlq.length}</p>
      <p class="metric-context">${state.dlq.length ? `item mais antigo <span class="bad">${relTime(oldestDlq)}</span>` : `<span class="good">vazia</span>`}</p>
    </div>
    <div class="metric" style="grid-column:1 / -1">
      <p class="metric-label">Latência p95 · gateway até a confirmação</p>
      <p class="metric-value">${p} <small>ms · meta abaixo de 300 ms</small></p>
      <div class="metric-bar" role="img" aria-label="Latência p95 de ${p} milissegundos, meta de 300"><i class="${p > 300 ? "over" : ""}" style="width:${Math.min(100, (p / 300) * 100)}%"></i></div>
      <p class="metric-context">${p > 300 ? `<span class="bad">acima da meta de 300 ms</span>` : `<span class="good">dentro da meta de 300 ms</span>`}</p>
    </div>`;
}

function orderStatusChip(order) {
  if (order.status === "done") return { text: "concluído", cls: "ok", marker: stateMarker("ok", "sm") };
  if (order.status === "stuck") return { text: `parado em ${serviceName(order.stuckService).toLowerCase()}`, cls: "err", marker: stateMarker("err", "sm") };
  return { text: "em andamento", cls: "run", marker: stateMarker("run", "sm") };
}

function renderJourney() {
  const order = state.orders.find((o) => o.id === state.focusedOrderId) || state.orders[0];
  const box = $("#journey");
  const statusEl = $("#journey-status");
  if (!order) { box.innerHTML = ""; return; }
  const chip = orderStatusChip(order);
  statusEl.innerHTML = `${chip.marker} ${esc(chip.text)}`;
  statusEl.className = "order-status " + chip.cls;

  const doneCount = order.steps.filter((s) => s.state === "done").length;
  const pct = Math.round((doneCount / order.steps.length) * 100);
  const totalMs = order.steps.reduce((acc, s) => acc + (s.ms || 0), 0);

  const stepsHtml = order.steps.map((step, i) => {
    const def = SERVICES[i];
    let icon = String(i + 1), desc = "aguardando a etapa anterior", cls = "";
    if (step.state === "done") { icon = "✓"; desc = def.action; cls = "is-done"; }
    if (step.state === "active") { icon = ""; desc = "processando…"; cls = "is-active"; }
    if (step.state === "failed") { icon = "×"; desc = `${def.name.toLowerCase()} fora do ar: evento na fila de erros após 3 tentativas`; cls = "is-failed"; }
    const retryHtml = step.state === "active" && order.retry && order.retry.nextAt
      ? `<span class="retry-note">tentativa ${order.retry.attempt} de 3 falhou · próxima em ${Math.max(0, (order.retry.nextAt - now()) / 1000).toFixed(1).replace(".", ",")} s</span>` : "";
    return `
    <li class="step ${cls}">
      <span class="step-icon" aria-hidden="true">${icon}</span>
      <div>
        <p class="step-name">${esc(def.name)}</p>
        <p class="step-desc ${step.state === "failed" ? "err" : ""}">${esc(desc)}</p>
        ${retryHtml}
      </div>
      <p class="step-time">${step.at ? `<b>${step.ms} ms</b>${clockStr(step.at)}` : step.state === "active" ? "<b>agora</b>" : "—"}</p>
    </li>`;
  }).join("");

  const summary = order.status === "done"
    ? `<strong>Pedido #${order.id} concluído</strong> em ${totalMs} ms de processamento somado, atravessando os cinco serviços com cada etapa registrada como evento.`
    : order.status === "stuck"
      ? `<strong>Pedido #${order.id} parado em ${serviceName(order.stuckService).toLowerCase()}.</strong> O restante do sistema segue operando. Recupere o serviço e reenvie o evento em “Precisa de atenção” para o pedido retomar daqui.`
      : `Acompanhe o pedido atravessar os serviços, etapa por etapa. Se uma etapa falhar, as tentativas e o diagnóstico aparecem aqui.`;

  box.innerHTML = `
    <dl class="journey-meta">
      <div><dt>Pedido</dt><dd>#${order.id}</dd></div>
      <div><dt>Cliente</dt><dd>${esc(order.client)}</dd></div>
      <div><dt>Total</dt><dd>${fmtBRL(order.total)}</dd></div>
      <div><dt>Correlation-id</dt><dd><button class="corr" type="button" data-copy="${corrId(order.id)}" title="Copiar correlation-id">${corrId(order.id)} ⧉</button></dd></div>
    </dl>
    <div class="journey-progress" role="progressbar" aria-valuenow="${pct}" aria-valuemin="0" aria-valuemax="100" aria-label="Progresso do pedido: ${pct} por cento">
      <i class="${order.status === "stuck" ? "failed" : ""}" style="width:${pct}%"></i>
    </div>
    <ol class="steps">${stepsHtml}</ol>
    <p class="journey-summary">${summary}</p>`;

  const copyBtn = box.querySelector("[data-copy]");
  if (copyBtn) copyBtn.addEventListener("click", () => {
    if (navigator.clipboard) navigator.clipboard.writeText(copyBtn.dataset.copy).catch(() => {});
    toast("Correlation-id copiado.");
  });
}

function renderOrders() {
  const list = $("#order-list");
  list.innerHTML = state.orders.slice(0, 6).map((o) => {
    const chip = orderStatusChip(o);
    return `
    <li>
      <button class="order-row ${o.id === state.focusedOrderId ? "is-focused" : ""}" type="button" data-order="${o.id}" aria-pressed="${o.id === state.focusedOrderId}">
        <span class="order-id">#${o.id}</span>
        <span class="order-client">${esc(o.client)} · ${esc(o.product)}</span>
        <span class="order-total">${fmtBRL(o.total)}</span>
        <span class="status-chip ${chip.cls}">${chip.marker} ${esc(chip.text)}</span>
      </button>
    </li>`;
  }).join("");
  list.querySelectorAll("[data-order]").forEach((b) => b.addEventListener("click", () => {
    state.focusedOrderId = Number(b.dataset.order);
    renderJourney(); renderOrders();
    if (state.filter === "order") renderEvents();
  }));
}

/* ================= Eventos: lista, filtros, drawer ================= */
function filteredEvents() {
  return state.events.filter((e) => {
    if (state.filter === "problems" && !e.problem) return false;
    if (state.filter === "order" && e.orderId !== state.focusedOrderId) return false;
    if (state.search) {
      const hay = `${e.type} ${e.desc} ${e.orderId || ""} ${e.service || ""}`.toLowerCase();
      if (!hay.includes(state.search.toLowerCase())) return false;
    }
    return true;
  });
}

function renderEvents() {
  if (state.paused) { renderPausedNote(); return; }
  const list = $("#event-list");
  const empty = $("#events-empty");
  const items = filteredEvents().slice(0, 40);
  empty.hidden = items.length > 0;
  list.innerHTML = items.map((e) => {
    const marker = e.problem ? stateMarker(e.kind === "warn" ? "warn" : "err", "sm") : "";
    const glyph = e.problem ? (e.kind === "warn" ? "! " : "× ") : "";
    return `
    <li>
      <button class="event-row ${e.problem ? "is-problem" : ""}" type="button" data-event="${e.id}">
        <span class="event-type-wrap">${marker}<span class="event-type ${e.kind}">${glyph}${esc(e.type)}</span></span>
        <span class="event-desc">${esc(e.desc)}</span>
        <span class="event-when">${relTime(e.ts)}</span>
      </button>
    </li>`;
  }).join("");
  list.querySelectorAll("[data-event]").forEach((b) => b.addEventListener("click", () => openDrawer(Number(b.dataset.event), b)));
}

function renderPausedNote() {
  const note = $("#paused-note");
  if (!state.paused) { note.hidden = true; return; }
  note.hidden = false;
  note.textContent = state.pausedCount
    ? `Fluxo pausado · ${state.pausedCount} ${state.pausedCount === 1 ? "evento novo" : "eventos novos"} aguardando. Retome para atualizar a lista.`
    : "Fluxo pausado. Retome para voltar a acompanhar os eventos.";
}

function openDrawer(eventId, trigger) {
  const e = state.events.find((x) => x.id === eventId);
  if (!e) return;
  state.lastFocus = trigger || document.activeElement;
  $("#drawer-title").textContent = e.type;
  const dlqItem = state.dlq.find((d) => d.orderId === e.orderId && d.service === e.service);
  const payload = e.payload || { tipo: e.type, correlation_id: e.corr, pedido_id: e.orderId, servico: e.service };
  $("#drawer-body").innerHTML = `
    <div class="drawer-section">
      <h3>Resumo</h3>
      <dl class="kv">
        <dt>Descrição</dt><dd>${esc(e.desc)}</dd>
        <dt>Pedido</dt><dd>${e.orderId ? "#" + e.orderId : "—"}</dd>
        <dt>Serviço</dt><dd>${e.service ? esc(serviceName(e.service)) : "sistema"}</dd>
        <dt>Correlation-id</dt><dd><span class="mono">${esc(e.corr)}</span></dd>
        <dt>Tentativas</dt><dd>${e.attempts}</dd>
        <dt>Registrado</dt><dd>${clockStr(e.ts)} (${relTime(e.ts)})</dd>
        <dt>Situação</dt><dd>${e.problem ? "problema registrado" : "processado normalmente"}</dd>
      </dl>
    </div>
    <div class="drawer-section">
      <h3>Histórico do evento</h3>
      <ul class="history">
        ${e.history.map((h) => `<li><time>${clockStr(h.ts)}</time>${/falhou|fila de erros/.test(h.text) ? stateMarker("err", "sm") : ""}<span>${esc(h.text)}</span></li>`).join("")}
      </ul>
    </div>
    <div class="drawer-section">
      <h3>Payload</h3>
      <pre class="payload">${esc(JSON.stringify(payload, null, 2)).replace(/&quot;([^&]+?)&quot;:/g, '<span class="pk">&quot;$1&quot;</span>:')}</pre>
    </div>
    ${dlqItem ? `
    <div class="drawer-section">
      <h3>Ação disponível</h3>
      <div class="drawer-actions">
        ${state.services[dlqItem.service].down
          ? `<button class="btn btn-primary btn-sm" type="button" data-drawer-recover="${dlqItem.service}">Recuperar ${esc(serviceName(dlqItem.service).toLowerCase())}</button>
             <span class="action-note">o reenvio fica disponível após a recuperação</span>`
          : `<button class="btn btn-primary btn-sm" type="button" data-drawer-resend="${dlqItem.id}">Reenviar evento</button>`}
      </div>
    </div>` : ""}`;
  $("#drawer").hidden = false;
  $("#drawer-backdrop").hidden = false;
  $("#drawer-close").focus();

  const rec = document.querySelector("[data-drawer-recover]");
  if (rec) rec.addEventListener("click", () => { setServiceDown(rec.dataset.drawerRecover, false); openDrawer(eventId, trigger); });
  const res = document.querySelector("[data-drawer-resend]");
  if (res) res.addEventListener("click", () => { closeDrawer(); resendDlq(res.dataset.drawerResend); });
}

function closeDrawer() {
  $("#drawer").hidden = true;
  $("#drawer-backdrop").hidden = true;
  if (state.lastFocus && state.lastFocus.focus) state.lastFocus.focus();
}

/* ================= Semente inicial ================= */
function seed() {
  const base = now();
  // pedidos concluídos recentes
  const doneData = [
    { id: 1043, client: "Fernanda A.", total: 74.90, product: "Camiseta azul", ago: 26 },
    { id: 1041, client: "Marina S.", total: 189.90, product: "Hub USB-C", ago: 95 },
    { id: 1040, client: "Carlos T.", total: 74.50, product: "Camiseta azul", ago: 160 },
    { id: 1039, client: "Ana Paula R.", total: 312.00, product: "Teclado mecânico", ago: 240 },
    { id: 1036, client: "Beatriz L.", total: 58.20, product: "Caneca de cerâmica", ago: 330 },
  ];
  doneData.forEach((d) => {
    const order = {
      id: d.id, client: d.client, total: d.total, product: d.product, status: "done",
      stepIndex: 5, createdAt: base - d.ago * 1000, retry: null, stuckService: null,
      steps: SERVICES.map((s, i) => ({ service: s.id, state: "done", ms: Math.round(s.baseMs * (0.8 + i * 0.07)), at: base - d.ago * 1000 + i * 900, note: null })),
    };
    state.orders.push(order);
    order.steps.forEach((st) => state.durations.push(st.ms));
  });
  state.focusedOrderId = 1043;

  // um item antigo na fila de erros, já reenviável (serviço saudável)
  state.dlq.push({
    id: "dlq-1035-estoque", orderId: 1035, service: "estoque", eventType: "estoque.reserva",
    reason: "conflito de versão do item SKU-221", attempts: 3, since: base - 4 * 60000,
    payload: { pedido_id: 1035, servico: "estoque", item: "SKU-221", tentativas: 3, correlation_id: corrId(1035) },
  });
  const stuckOrder = {
    id: 1035, client: "Rafael D.", total: 129.90, product: "Livro de algoritmos", status: "stuck",
    stepIndex: 3, createdAt: base - 4 * 60000, retry: null, stuckService: "estoque",
    steps: SERVICES.map((s, i) => i < 3
      ? { service: s.id, state: "done", ms: s.baseMs, at: base - 4 * 60000 + i * 800, note: null }
      : i === 3
        ? { service: s.id, state: "failed", ms: null, at: null, note: "conflito de versão do item SKU-221" }
        : { service: s.id, state: "pending", ms: null, at: null, note: null }),
  };
  state.orders.push(stuckOrder);
  state.orders.sort((a, b) => b.id - a.id);

  // histórico de eventos
  const seedEvents = [
    { type: "evento.dlq", desc: "estoque.reserva do pedido #1035 foi para a fila de erros", orderId: 1035, service: "estoque", kind: "err", problem: true, ago: 240, attempts: 3 },
    { type: "pedido.concluido", desc: "pedido #1043 concluído: atravessou os cinco serviços", orderId: 1043, kind: "ok", ago: 24 },
    { type: "notificacao.enviada", desc: "pedido #1043: avisou o cliente da confirmação", orderId: 1043, service: "notificacoes", kind: "ok", ago: 25 },
    { type: "estoque.reservado", desc: "pedido #1043: reservou os itens", orderId: 1043, service: "estoque", kind: "ok", ago: 26 },
    { type: "pagamento.aprovado", desc: "pedido #1043: aprovou o pagamento via Pix", orderId: 1043, service: "pagamentos", kind: "ok", ago: 27 },
    { type: "pedido.validado", desc: "pedido #1043: validou e criou o pedido", orderId: 1043, service: "pedidos", kind: "ok", ago: 28 },
    { type: "pedido.criado", desc: "pedido #1043 entrou pelo gateway", orderId: 1043, service: "gateway", ago: 29 },
    { type: "dlq.reenviado", desc: "pagamento.recusado do pedido #1037 reprocessado com sucesso", orderId: 1037, service: "pagamentos", kind: "ok", ago: 180 },
    { type: "pedido.concluido", desc: "pedido #1041 concluído: atravessou os cinco serviços", orderId: 1041, kind: "ok", ago: 95 },
    { type: "pedido.concluido", desc: "pedido #1040 concluído: atravessou os cinco serviços", orderId: 1040, kind: "ok", ago: 160 },
  ];
  seedEvents.forEach((e) => {
    state.events.push({
      id: ++state.eventSeq, type: e.type, desc: e.desc, orderId: e.orderId || null,
      service: e.service || null, kind: e.kind || "info", problem: !!e.problem,
      ts: base - e.ago * 1000, corr: e.orderId ? corrId(e.orderId) : "corr-sys",
      attempts: e.attempts || 1,
      payload: e.orderId ? { pedido_id: e.orderId, servico: e.service, correlation_id: corrId(e.orderId) } : null,
      history: [{ ts: base - e.ago * 1000, text: "evento publicado no barramento" }],
    });
  });
  state.events.sort((a, b) => b.ts - a.ts);
  state.buckets = [180, 210, 195, 240, 260, 230, 285, 300, 270, 310, 295, 320];
}

/* ================= Ligação de controles ================= */
function renderAll() {
  renderVerdict();
  renderTopology();
  renderAttention();
  renderMetrics();
  renderJourney();
  renderOrders();
  renderEvents();
}

function init() {
  seed();
  renderAll();

  $("#btn-new-order").addEventListener("click", () => newOrder());
  $("#drawer-close").addEventListener("click", closeDrawer);
  $("#drawer-backdrop").addEventListener("click", closeDrawer);
  document.addEventListener("keydown", (ev) => {
    if (ev.key === "Escape" && !$("#drawer").hidden) closeDrawer();
    if (ev.key === "/" && !/INPUT|TEXTAREA/.test(document.activeElement.tagName)) {
      ev.preventDefault();
      $("#event-search").focus();
    }
  });

  document.querySelectorAll("[data-filter]").forEach((chip) => {
    chip.addEventListener("click", () => {
      document.querySelectorAll("[data-filter]").forEach((c) => { c.classList.remove("is-active"); c.setAttribute("aria-pressed", "false"); });
      chip.classList.add("is-active");
      chip.setAttribute("aria-pressed", "true");
      state.filter = chip.dataset.filter;
      renderEvents();
    });
  });
  $("#event-search").addEventListener("input", (ev) => { state.search = ev.target.value.trim(); renderEvents(); });
  $("#btn-clear-filter").addEventListener("click", () => {
    state.search = ""; $("#event-search").value = "";
    document.querySelector('[data-filter="all"]').click();
  });
  $("#btn-pause").addEventListener("click", (ev) => {
    state.paused = !state.paused;
    ev.currentTarget.textContent = state.paused ? "Retomar fluxo" : "Pausar fluxo";
    ev.currentTarget.setAttribute("aria-pressed", String(state.paused));
    if (!state.paused) { state.pausedCount = 0; renderEvents(); }
    renderPausedNote();
  });

  // relógio, tempos relativos e durações de incidente
  setInterval(() => {
    $("#clock").textContent = clockStr(now());
    renderVerdict();
    renderTopology();
    renderAttention();
    renderMetrics();
    if (!state.paused) renderEvents();
    const focused = state.orders.find((o) => o.id === state.focusedOrderId);
    if (focused && focused.retry && focused.retry.nextAt) renderJourney();
  }, 1000);

  // sparkline de eventos/min
  setInterval(() => {
    state.buckets.push(eventsPerMin());
    if (state.buckets.length > 16) state.buckets.shift();
  }, 10000);

  $("#clock").textContent = clockStr(now());
}

document.addEventListener("DOMContentLoaded", init);
