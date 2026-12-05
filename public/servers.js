const frame = window.frameElement;
const refreshButton = document.getElementById('servers-refresh');
const message = document.getElementById('servers-message');
const list = document.getElementById('servers-list');
const checked = document.getElementById('servers-checked');
const template = document.getElementById('server-card');
const cards = new Map();
const timestamp = new Intl.DateTimeFormat('ru-RU', { timeZone: 'Europe/Samara', dateStyle: 'short', timeStyle: 'short' });
const dateFormat = new Intl.DateTimeFormat('ru-RU', { timeZone: 'UTC', dateStyle: 'long' });
const metricFormat = new Intl.NumberFormat('ru-RU', { maximumFractionDigits: 1 });
const dollarFormat = new Intl.NumberFormat('ru-RU', { style: 'currency', currency: 'USD' });
const gigabyte = 1e9;
let today;
let loaded = false;
let refreshing = false;

function isVisible() {
  return !document.hidden && !frame?.hidden;
}

class SessionExpired extends Error {}
class CreationDateExists extends Error {
  constructor(dates) {
    super('Creation date already saved');
    this.dates = dates;
  }
}

async function request(path, options = {}) {
  const response = await fetch('/api/servers' + path, {
    redirect: 'manual',
    signal: AbortSignal.timeout(10000),
    ...options,
  });
  if (response.type === 'opaqueredirect' || response.status === 401 || response.status === 403) {
    throw new SessionExpired();
  }
  if (response.status === 409) throw new CreationDateExists(await response.json());
  if (!response.ok) throw new Error(`HTTP ${response.status}`);
  return response.json();
}

function showError(element, error, fallback) {
  element.textContent = fallback;
  if (error instanceof SessionExpired) {
    const login = document.createElement('a');
    login.href = '/#servers';
    login.textContent = 'Войдите снова';
    element.replaceChildren('Сеанс завершён. ', login);
  }
  element.hidden = false;
}

function renderPayments() {
  for (const card of cards.values()) {
    const { dueDate, paymentDate, paymentStatus } = card;
    const formatted = dueDate ? dateFormat.format(new Date(dueDate)) : '—';
    if (paymentDate.textContent !== formatted) paymentDate.textContent = formatted;
    paymentStatus.hidden = !dueDate;
    if (!dueDate) continue;
    const days = (Date.parse(dueDate) - Date.parse(today)) / 86400000;
    const label = days < 0 ? 'Оплата просрочена' : days === 0 ? 'Оплатить сегодня' : `Через ${days} дн.`;
    if (paymentStatus.textContent !== label) paymentStatus.textContent = label;
    paymentStatus.dataset.state = days < 0 ? 'late' : days <= 7 ? 'soon' : 'idle';
  }
}

function renderMonthlyCost(servers) {
  const known = servers.filter(({ monthlyCostCents }) => Number.isInteger(monthlyCostCents));
  const total = known.reduce((sum, { monthlyCostCents }) => sum + monthlyCostCents, 0);
  document.getElementById('servers-cost-label').textContent = known.length === servers.length ? 'Всего в месяц' : 'Известные расходы в месяц';
  document.getElementById('servers-cost').textContent = known.length ? dollarFormat.format(total / 100) : '—';
}

function renderMeter(meter, used, total, format) {
  const progress = meter.querySelector('progress');
  const output = meter.querySelector('output');
  const percent = used !== null && total ? used / total * 100 : 0;
  progress.value = Math.min(100, percent);
  progress.dataset.state = percent >= 90 ? 'high' : percent >= 75 ? 'warn' : 'normal';
  const label = used === null ? 'Нет данных' : total ? `${format(used)} / ${format(total)}` : `${format(used)} · лимит не задан`;
  if (output.textContent !== label) output.textContent = label;
  if (progress.getAttribute('aria-valuetext') !== label) progress.setAttribute('aria-valuetext', label);
}

function bindPassword(card, serverId) {
  const details = card.querySelector('.server-details');
  const password = card.querySelector('.server-password');
  const reveal = card.querySelector('.server-reveal');
  const feedback = card.querySelector('.server-password-message');
  let visible = false;
  let requestNumber = 0;

  function mask() {
    requestNumber++;
    visible = false;
    password.textContent = '••••••••';
    reveal.textContent = 'Показать';
    reveal.disabled = false;
    feedback.hidden = true;
  }

  details.addEventListener('toggle', () => { if (!details.open) mask(); });
  reveal.addEventListener('click', async () => {
    if (visible) {
      mask();
      return;
    }
    const pending = ++requestNumber;
    reveal.disabled = true;
    feedback.hidden = true;
    try {
      const result = await request(`/access/${serverId}`, { cache: 'no-store' });
      if (requestNumber !== pending || !details.open || !isVisible()) return;
      password.textContent = result.password;
      visible = true;
      reveal.textContent = 'Скрыть';
    } catch (error) {
      if (requestNumber === pending && details.open) showError(feedback, error, 'Пароль недоступен.');
    } finally {
      if (requestNumber === pending) reveal.disabled = false;
    }
  });
  return mask;
}

function bindMetrics(card, serverId) {
  const memory = card.querySelector('[data-resource=memory]');
  const disk = card.querySelector('[data-resource=disk]');
  const trafficMeter = card.querySelector('[data-resource=traffic]');
  const note = card.querySelector('.server-metrics-note');
  const form = card.querySelector('.server-traffic-form');
  const limit = form.elements.limit;
  const period = form.querySelector('.server-traffic-period');
  const feedback = form.querySelector('.server-traffic-message');
  const save = form.querySelector('button');
  let config;
  let saving = false;
  let savedAt = -Infinity;

  const size = (bytes) => `${metricFormat.format(bytes / gigabyte)} ГБ`;
  const trafficSize = (bytes) => bytes > 0 && bytes < gigabyte
    ? `${metricFormat.format(bytes / 1e6)} МБ` : size(bytes);
  const dirty = () => config && limit.value !== String(config.limitGb ?? '');

  function updateButton() {
    save.disabled = saving || !dirty() || !form.checkValidity();
  }

  function syncTraffic(traffic, keepDraft) {
    if (!traffic) return;
    if (!keepDraft) {
      limit.value = traffic.limitGb ?? '';
    }
    config = traffic;
    renderMeter(trafficMeter, traffic.used, traffic.limit, trafficSize);
    const start = dateFormat.format(new Date(traffic.periodStart));
    const countedSince = traffic.since && traffic.since > traffic.periodStart
      ? ` · учёт с ${dateFormat.format(new Date(traffic.since))}` : '';
    period.textContent = `Период с ${start}${countedSince}`;
    updateButton();
  }

  form.addEventListener('input', () => {
    feedback.hidden = true;
    updateButton();
  });
  form.addEventListener('submit', async (event) => {
    event.preventDefault();
    if (save.disabled) return;
    const data = { limitGb: limit.value ? limit.valueAsNumber : null };
    saving = limit.disabled = save.disabled = true;
    feedback.hidden = true;
    try {
      const saved = await request(`/traffic/${serverId}`, {
        method: 'PUT', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(data),
      });
      savedAt = performance.now();
      syncTraffic(saved, false);
      feedback.setAttribute('data-saved', '');
      feedback.textContent = 'Лимит сохранён';
      feedback.hidden = false;
    } catch (error) {
      feedback.removeAttribute('data-saved');
      showError(feedback, error, 'Не удалось сохранить лимит.');
    } finally {
      saving = limit.disabled = false;
      updateButton();
    }
  });

  return (server, requestedAt) => {
    const { resources } = server;
    renderMeter(memory, ...(resources?.memory ?? [null, null]), size);
    renderMeter(disk, ...(resources?.disk ?? [null, null]), size);
    note.hidden = !resources || Date.now() - Date.parse(resources.sampledAt) < 300000;
    if (!note.hidden) note.textContent = `Последний замер ${timestamp.format(new Date(resources.sampledAt))}`;
    if (!saving && requestedAt >= savedAt) syncTraffic(server.traffic, dirty());
  };
}

function addCard(server) {
  const card = template.content.cloneNode(true);
  const form = card.querySelector('form');
  const input = form.querySelector('input');
  const save = form.querySelector('[type=submit]');
  const feedback = form.querySelector('.server-payment-feedback');
  const created = card.querySelector('.server-created');
  const createdDate = created.querySelector('time');
  let saving = false;
  const entry = {
    createdOn: null,
    dueDate: null,
    paymentDate: card.querySelector('.server-payment-date'),
    paymentStatus: card.querySelector('.server-payment-status'),
    monthlyCost: card.querySelector('.server-monthly-cost'),
    sshStatus: card.querySelector('.server-pill'),
    maskPassword: bindPassword(card, server.id),
    syncMetrics: bindMetrics(card, server.id),
    syncDates(data) {
      if (entry.createdOn && !data.createdOn) return;
      entry.dueDate = data.dueDate;
      if (data.createdOn) {
        if (!entry.createdOn) {
          entry.createdOn = data.createdOn;
          createdDate.dateTime = data.createdOn;
          createdDate.textContent = dateFormat.format(new Date(data.createdOn));
          created.hidden = false;
          form.remove();
        }
        return;
      }
      input.max = today;
      updateForm();
    },
  };
  card.querySelector('h3').textContent = server.name;
  card.querySelector('.server-ip').textContent = server.address;

  function updateForm() {
    save.disabled = saving || !input.validity.valid;
  }

  input.addEventListener('input', () => {
    feedback.hidden = true;
    updateForm();
  });

  form.addEventListener('submit', async (event) => {
    event.preventDefault();
    if (save.disabled) return;
    const createdOn = input.value;
    saving = input.disabled = save.disabled = true;
    feedback.hidden = true;
    try {
      const saved = await request(`/payments/${server.id}`, {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ createdOn }),
      });
      entry.syncDates(saved);
      renderPayments();
    } catch (error) {
      if (error instanceof CreationDateExists) {
        entry.syncDates(error.dates);
        renderPayments();
      } else {
        showError(feedback, error, 'Не удалось сохранить дату. Попробуйте ещё раз.');
      }
    } finally {
      saving = input.disabled = false;
      updateForm();
    }
  });

  cards.set(server.id, entry);
  list.append(card);
  return entry;
}

async function refresh() {
  if (refreshing) return;
  refreshing = refreshButton.disabled = true;
  refreshButton.textContent = 'Проверяем…';
  try {
    const requestedAt = performance.now();
    const inventory = await request('/inventory');
    const { servers } = inventory;
    today = inventory.today;
    for (const server of servers) {
      const card = cards.get(server.id) ?? addCard(server);
      card.syncDates(server);
      card.syncMetrics(server, requestedAt);
      const cost = Number.isInteger(server.monthlyCostCents) ? dollarFormat.format(server.monthlyCostCents / 100) : '—';
      if (card.monthlyCost.textContent !== cost) card.monthlyCost.textContent = cost;
    }
    if (!loaded) {
      document.getElementById('servers-total').textContent = servers.length;
      document.querySelector('.servers-counters').hidden = false;
      document.querySelector('.servers-list-header').hidden = false;
      loaded = true;
    }
    renderPayments();
    renderMonthlyCost(servers);
    const { statuses, checkedAt } = await request('/status');
    let up = 0;
    let down = 0;
    for (const [id, { sshStatus }] of cards) {
      if (statuses[id] === true) {
        sshStatus.textContent = 'SSH доступен';
        sshStatus.dataset.state = 'up';
        up++;
      } else if (statuses[id] === false) {
        sshStatus.textContent = 'SSH недоступен';
        sshStatus.dataset.state = 'down';
        down++;
      }
    }
    document.getElementById('servers-up').textContent = up;
    document.getElementById('servers-down').textContent = down;
    checked.textContent = `Проверено ${timestamp.format(new Date(checkedAt))} (Самара)`;
    message.hidden = true;
  } catch (error) {
    showError(message, error, loaded ? 'Не удалось обновить данные серверов.' : 'Не удалось загрузить список серверов.');
  } finally {
    refreshing = refreshButton.disabled = false;
    refreshButton.textContent = 'Проверить сейчас';
  }
}

function refreshVisible() {
  if (isVisible()) refresh();
  else for (const card of cards.values()) card.maskPassword();
}

refreshButton.addEventListener('click', refresh);
if (frame) new MutationObserver(refreshVisible).observe(frame, { attributeFilter: ['hidden'] });
document.addEventListener('visibilitychange', refreshVisible);
setInterval(refreshVisible, 60000);
refreshVisible();
