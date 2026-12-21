export function scanMeshForm(mode, draft = []) {
  const validHost = ["school.mos.ru", "dnevnik.mos.ru", "uchebnik.mos.ru"].includes(location.hostname);
  const validPath = /\/(?:webtests|exam|cms\/materials|diary\/homeworks?)(?:\/|$)/i.test(location.pathname);
  if (!validHost || !validPath || location.protocol !== "https:") {
    return { error: "Открой карточку теста на сайте МЭШ в этой вкладке." };
  }

  const questionSelector = "fieldset,[data-question-id],[data-question],.question,.task";
  const groupSelector = "[role=radiogroup],[role=group]";
  const nativeSelector = "input[type=radio],input[type=checkbox],input[type=text],input[type=number],input:not([type]),textarea";
  const controlSelector = nativeSelector + ",[role=radio],[role=checkbox]";
  const visible = (el) =>
    Boolean(el.getClientRects().length && getComputedStyle(el).visibility !== "hidden" && !el.closest("[hidden],[aria-hidden=true]"));
  const clean = (value) => String(value || "").replace(/\s+/g, " ").trim();
  const labelsOf = (el) => [...(el.labels || [])];
  const controlType = (el) => el.getAttribute("role") || el.type || "text";
  const checked = (el) => el.checked === true || el.getAttribute("aria-checked") === "true";
  const controlVisible = (el) => visible(el) || labelsOf(el).some(visible);
  const controlLabel = (el) =>
    clean(labelsOf(el).map((label) => label.innerText).join(" ")
      || el.getAttribute("aria-label")
      || (el.getAttribute("aria-labelledby") || "").split(/\s+/).map((id) => document.getElementById(id)?.innerText).join(" ").trim()
      || el.innerText || el.parentElement.innerText);

  const groups = new Map();
  for (const control of document.querySelectorAll(controlSelector)) {
    if (!control.matches(nativeSelector) && control.querySelector(nativeSelector)) continue;
    if (!controlVisible(control) || control.matches(":disabled,[aria-disabled=true]") || control.readOnly) continue;
    const group = control.closest(questionSelector) || control.closest(groupSelector);
    if (!group || !visible(group)) continue;
    if (!groups.has(group)) groups.set(group, []);
    groups.get(group).push(control);
  }

  function selectedKind(controls) {
    if (controls.every((el) => controlType(el) === "radio") && controls.length > 1) return "one";
    if (controls.every((el) => controlType(el) === "checkbox") && controls.length > 1) return "many";
    if (controls.length === 1 && !["radio", "checkbox"].includes(controlType(controls[0]))) return "text";
    return null;
  }

  function collectImages(group, controls) {
    const images = [];
    let unavailable = false;
    const candidates = [...group.querySelectorAll("img")].filter(visible);
    for (const picture of candidates) {
      // Ignore decorative icons and images nested in the surrounding application chrome.
      if (picture.getAttribute("role") === "presentation" || picture.getBoundingClientRect().width <= 24) continue;
      if (images.length === 4 || !picture.complete || !picture.naturalWidth) {
        unavailable = true;
        continue;
      }
      try {
        const scale = Math.min(1, 850 / Math.max(picture.naturalWidth, picture.naturalHeight));
        const surface = document.createElement("canvas");
        surface.width = Math.max(1, Math.round(picture.naturalWidth * scale));
        surface.height = Math.max(1, Math.round(picture.naturalHeight * scale));
        const context = surface.getContext("2d");
        context.fillStyle = "white";
        context.fillRect(0, 0, surface.width, surface.height);
        context.drawImage(picture, 0, 0, surface.width, surface.height);
        const data = surface.toDataURL("image/jpeg", .82);
        if (!data.startsWith("data:image/jpeg;base64,") || data.length > 1_000_000) {
          unavailable = true;
          continue;
        }
        const optionIndex = controls.findIndex((control) => control.contains(picture) || labelsOf(control).some((label) => label.contains(picture)));
        images.push({ data, optionIndex });
      } catch {
        unavailable = true;
      }
    }
    return { images, unavailable };
  }

  const items = [];
  let existing = 0;
  let skipped = 0;
  for (const [group, controls] of groups) {
    const kind = selectedKind(controls);
    if (!kind || controls.length > 15) {
      skipped++;
      continue;
    }
    if (controls.some((el) => kind === "text" ? el.value.trim() : checked(el))) {
      existing++;
      continue;
    }
    const optionLabels = kind === "text" ? [] : controls.map(controlLabel);
    const questionTag = group.querySelector("legend,[data-question-text],.question-text,.task-text,[role=heading],h1,h2,h3");
    let prompt = clean(questionTag?.innerText || group.innerText);
    if (!prompt || prompt.length > 4500) {
      skipped++;
      continue;
    }
    const media = collectImages(group, controls);
    if (media.unavailable) {
      skipped++;
      continue;
    }
    const options = optionLabels.map((label, index) => {
      const pictures = media.images.flatMap((image, pictureIndex) => image.optionIndex === index ? [pictureIndex + 1] : []);
      const pictureText = pictures.length ? " (рисунок " + pictures.join(", ") + ")" : "";
      return (label || "Вариант " + (index + 1)) + pictureText;
    });
    if (options.some((label) => label.length > 500)) {
      skipped++;
      continue;
    }
    if (media.images.length) {
      prompt += " Номера рисунков соответствуют порядку изображений этого вопроса.";
    }
    items.push({ kind, prompt, options, controls, images: media.images.map((image) => image.data) });
  }

  function fingerprint(item) {
    return JSON.stringify([item.kind, item.prompt, item.options, item.images.map((image) => [image.length, image.slice(-120)])]);
  }

  if (mode === "read") {
    return {
      existing, skipped: skipped + Math.max(0, items.length - 8),
      items: items.slice(0, 8).map((item, index) => ({
        id: "q" + (index + 1), fingerprint: fingerprint(item), prompt: item.prompt,
        kind: item.kind, options: item.options, images: item.images,
      })),
    };
  }

  let filled = 0;
  for (const answer of draft) {
    // Match the exact, still unanswered question. Ignore duplicated descriptions.
    const matches = items.filter((item) => fingerprint(item) === answer.fingerprint);
    if (matches.length !== 1) continue;
    const item = matches[0];
    const first = item.controls[0];
    if (!first.isConnected || !controlVisible(first)) continue;
    if (item.kind === "text") {
      if (typeof answer.text !== "string" || first.value.trim()) continue;
      const native = first instanceof HTMLTextAreaElement ? HTMLTextAreaElement : HTMLInputElement;
      const setValue = Object.getOwnPropertyDescriptor(native.prototype, "value").set;
      setValue.call(first, answer.text);
      if (first.value !== answer.text) continue;
      first.dispatchEvent(new Event("input", { bubbles: true }));
      first.dispatchEvent(new Event("change", { bubbles: true }));
      filled++;
    } else {
      const indexes = Array.isArray(answer.choices) ? answer.choices : [];
      if (
        !indexes.length || (item.kind === "one" && indexes.length !== 1)
        || indexes.some((index) => !Number.isInteger(index) || !item.controls[index]?.isConnected)
        || item.controls.some(checked)
      ) continue;
      for (const index of new Set(indexes)) {
        const control = item.controls[index];
        if (control.isConnected && controlVisible(control) && !checked(control)) control.click();
      }
      if ([...new Set(indexes)].every((index) => checked(item.controls[index]))) filled++;
    }
  }
  return { filled };
}
