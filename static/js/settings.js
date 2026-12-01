const form = document.getElementById("settings-form");
const feedback = document.getElementById("settings-feedback");
const counts = document.getElementById("queue-counts");
const resources = document.getElementById("resource-counts");
const leanReuse = document.getElementById("lean-reuse-counts");
const leanLimit = document.getElementById("maxConcurrentLean");
const leanHelp = document.getElementById("lean-concurrency-help");
const applyCallLimit = document.getElementById("apply-call-limit");

function showActivity(data) {
  counts.textContent = `${data.queue.running} running · ${data.queue.queued} queued`;
  resources.textContent = `Lean checks ${data.lean.active} / ${data.lean.limit} · Peak ${data.lean.peak} · Model requests ${data.provider.active} / ${data.provider.limit}`;
  if (data.leanExecution) {
    const execution = data.leanExecution;
    leanReuse.textContent = `${execution.cache.hits} cached results · ${execution.workerReuses} warm checks · ${execution.workers} retained workers`;
  }
  if (Number(leanLimit.max) !== data.lean.capacity) {
    leanLimit.max = data.lean.capacity;
    leanHelp.textContent = `Use 0 for automatic sizing (${data.lean.capacity} on this server).`;
  }
}

let refreshing = false;
async function refreshActivity() {
  if (document.hidden || refreshing) return;
  refreshing = true;
  try {
    const response = await fetch("/api/settings", {cache: "no-store"});
    if (!response.ok) throw new Error();
    showActivity(await response.json());
  } catch {
    resources.textContent = "Live resource counts unavailable.";
  } finally {
    refreshing = false;
  }
}
setInterval(refreshActivity, 5000);
document.addEventListener("visibilitychange", refreshActivity);

form.addEventListener("submit", async event => {
  event.preventDefault();
  const settings = Object.fromEntries(Array.from(new FormData(form), ([key, value]) => [key, Number(value)]));
  const submit = form.querySelector('button[type="submit"]');
  submit.disabled = true;
  try {
    const response = await fetch("/api/settings", {
      method: "PUT", headers: {"Content-Type": "application/json"}, body: JSON.stringify(settings),
    });
    const data = await response.json();
    if (!response.ok) throw new Error(data.error || response.statusText);
    showActivity(data);
    feedback.textContent = "Settings saved.";
  } catch (error) {
    feedback.textContent = error.message;
  } finally {
    submit.disabled = false;
  }
});

applyCallLimit?.addEventListener("click", async () => {
  const input = document.getElementById("maxCalls");
  if (!input.reportValidity()) return;
  const output = document.getElementById("call-limit-feedback");
  applyCallLimit.disabled = true;
  output.textContent = "";
  try {
    const response = await fetch(`/api/session/${applyCallLimit.dataset.session}/control`, {
      method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify({command: "call-limit", maxCalls: input.valueAsNumber}),
    });
    const data = await response.json();
    if (!response.ok) throw new Error(data.error || response.statusText);
    output.textContent = `This search now allows ${data.maxCalls} model calls per attempt.`;
  } catch (error) {
    output.textContent = error.message;
  } finally {
    applyCallLimit.disabled = false;
  }
});
