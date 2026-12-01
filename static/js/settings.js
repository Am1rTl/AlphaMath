const form = document.getElementById("settings-form");
const feedback = document.getElementById("settings-feedback");
const counts = document.getElementById("queue-counts");
form.addEventListener("submit", async event => {
  event.preventDefault();
  const settings = Object.fromEntries(Array.from(new FormData(form), ([key, value]) => [key, Number(value)]));
  const submit = form.querySelector("button");
  submit.disabled = true;
  try {
    const response = await fetch("/api/settings", {
      method: "PUT", headers: {"Content-Type": "application/json"}, body: JSON.stringify(settings),
    });
    const data = await response.json();
    if (!response.ok) throw new Error(data.error || response.statusText);
    counts.textContent = `${data.queue.running} running · ${data.queue.queued} queued`;
    feedback.textContent = "Settings saved.";
  } catch (error) {
    feedback.textContent = error.message;
  } finally {
    submit.disabled = false;
  }
});
