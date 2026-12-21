import { scanMeshForm } from "./page.js";

const key = document.querySelector("#key");
const button = document.querySelector("#fill");
const status = document.querySelector("#status");
key.value = (await chrome.storage.local.get("bridgeKey")).bridgeKey || "";

async function onTab(tab, mode, answers = []) {
  const results = await chrome.scripting.executeScript({
    target: { tabId: tab.id },
    func: scanMeshForm,
    args: [mode, answers],
  });
  const result = results[0]?.result;
  if (!result || result.error) throw new Error(result?.error || "Вкладка с ЦДЗ недоступна.");
  return result;
}

button.addEventListener("click", async () => {
  const bridgeKey = key.value.trim();
  if (!/^[A-Za-z0-9_-]{43}$/.test(bridgeKey)) {
    status.textContent = "Вставь ключ из команды bridge-key.";
    return;
  }
  button.disabled = true;
  try {
    await chrome.storage.local.set({ bridgeKey });
    const [tab] = await chrome.tabs.query({ active: true, currentWindow: true });
    const current = await onTab(tab, "read");
    if (!current.items.length) {
      status.textContent = current.existing
        ? "Подходящие вопросы уже заполнены."
        : "Вопросы ещё не загрузились или у теста другой формат. Открой вопрос в отдельной вкладке.";
      return;
    }
    status.textContent = "Решаю: " + current.items.length + " вопр.";
    let response;
    try {
      response = await fetch("http://127.0.0.1:8765/solve", {
        method: "POST",
        headers: { "Content-Type": "application/json", "Authorization": "Bearer " + bridgeKey },
        body: JSON.stringify({ items: current.items.map(({ fingerprint, ...item }) => item) }),
        signal: AbortSignal.timeout(190000),
      });
    } catch {
      throw new Error("Не удалось связаться с локальным помощником. Запусти fill-bridge на этом компьютере.");
    }
    const reply = await response.json();
    if (!response.ok) throw new Error(reply.error || "Не удалось получить ответы.");
    const fingerprints = new Map(current.items.map((item) => [item.id, item.fingerprint]));
    const answers = reply.answers
      .filter((answer) => fingerprints.has(answer.id))
      .map((answer) => ({ ...answer, fingerprint: fingerprints.get(answer.id) }));
    const result = await onTab(tab, "fill", answers);
    const skipped = current.items.length - result.filled + current.skipped;
    status.textContent = "Заполнено: " + result.filled + ". "
      + (skipped ? "Пропущено: " + skipped + ". " : "")
      + (result.filled ? "Проверь ответы перед отправкой в МЭШ." : "Проверь формат страницы или поддержку фото у модели.");
  } catch (error) {
    status.textContent = error.message || "Не удалось заполнить вопросы.";
  } finally {
    button.disabled = false;
  }
});
