const ANSWERS = "input:not([type=hidden]), select, textarea";
const TYPING = "input:not([type=checkbox]):not([type=radio]), textarea";

export function guideForm(form, { submit = form?.querySelector?.('button[type="submit"]'),
  validate, validateStep, onStep, nextStep, backStep, enterSubmits = false, available = () => true, paused = () => false } = {}) {
  if (!form?.ownerDocument || !submit) return null;
  const document = form.ownerDocument;
  const view = document.defaultView;
  const make = (tag, className = "") => {
    const node = document.createElement(tag);
    node.className = className;
    return node;
  };
  const head = make("div", "question-header");
  const count = make("span", "question-count");
  const progress = make("progress", "question-progress");
  progress.setAttribute("aria-label", "Question progress");
  head.append(count, progress);
  const error = make("p", "question-error");
  error.setAttribute("role", "alert");
  const back = make("button", "secondary question-back");
  back.type = "button"; back.textContent = "Back";
  const next = make("button", "primary question-next");
  next.type = "button"; next.textContent = "Continue";
  form.prepend(head);
  submit.before(error, back, next);
  form.classList.add("guided-form");
  form.noValidate = true;

  let current, touch, motion;
  function visible(step) {
    for (let node = step; node !== form; node = node.parentElement) {
      if (node.hidden) return false;
    }
    return available(step);
  }
  function steps() { return [...form.querySelectorAll("[data-question]")]; }
  function answers(step) { return [...step.querySelectorAll(ANSWERS)]; }

  function choices(step) {
    if (!step) return;
    const select = step.querySelector("select[data-choices]");
    if (!select) return;
    const label = select.closest("label");
    const adjacent = (label || select).nextElementSibling;
    let tiles = adjacent?.matches(".question-choices") ? adjacent : null;
    const options = [...select.options].filter(option => option.value);
    if (!options.length || (options.length > 8 && select.dataset.choices !== "all")) {
      select.hidden = false;
      tiles?.remove();
      return;
    }
    if (!tiles) {
      tiles = make("div", "question-choices");
      tiles.setAttribute("role", "group");
      tiles.setAttribute("aria-label", step.querySelector(".question-title")?.textContent || select.name);
      (label || select).after(tiles);
    }
    select.hidden = true;
    tiles.replaceChildren(...options.map(option => {
      const tile = make("button", "secondary");
      tile.type = "button"; tile.textContent = option.textContent;
      tile.setAttribute("aria-pressed", String(select.value === option.value));
      tile.disabled = option.disabled || select.disabled || paused();
      tile.addEventListener("click", () => {
        if (select.value !== option.value) {
          select.value = option.value;
          select.dispatchEvent(new view.Event("input", { bubbles: true }));
          select.dispatchEvent(new view.Event("change", { bubbles: true }));
        }
        if (current === step) advance();
      });
      return tile;
    }));
  }
  function render() {
    const all = steps();
    const active = all.filter(visible);
    if (!active.includes(current)) current = active[0];
    const index = active.indexOf(current);
    for (const step of all) step.dataset.questionCurrent = String(step === current);
    head.hidden = active.length < 2;
    count.textContent = `Step ${index + 1} of ${active.length}`;
    progress.max = Math.max(1, active.length);
    progress.value = index + 1;
    back.hidden = index <= 0 && !backStep?.(current, active);
    next.hidden = !current || index === active.length - 1;
    submit.hidden = !current || !next.hidden;
    next.disabled = back.disabled = paused();
    const input = current && answers(current)[0];
    next.textContent = current?.dataset.next ||
      (current?.hasAttribute("data-optional") && !input?.value ? "Skip" : "Continue");
    return active;
  }
  function show(step, { focus = true, backwards = false, animate = true } = {}) {
    current = step;
    error.textContent = "";
    render();
    choices(current);
    if (!current) return;
    onStep?.(current);
    if (!focus) return;
    const input = answers(current).find(node => !node.hidden && !node.disabled && node.matches(TYPING));
    const heading = current.querySelector(".question-title");
    const target = input || heading || submit;
    if (target === heading) target.tabIndex = -1;
    target.focus({ preventScroll: true });
    const panel = current.getBoundingClientRect();
    const viewport = view.visualViewport;
    const top = viewport?.offsetTop || 0;
    if (panel.top < top + 12 || panel.top > top + (viewport?.height || view.innerHeight) * 0.55) {
      current.scrollIntoView({ block: "start" });
    }
    motion?.cancel();
    if (animate && !view.matchMedia("(prefers-reduced-motion: reduce)").matches) {
      motion = current.animate?.([
        { opacity: 0.45, transform: `translateX(${backwards ? -18 : 18}px)` },
        { opacity: 1, transform: "translateX(0)" },
      ], { duration: 180, easing: "ease-out" });
    }
  }
  function problem(step) {
    for (const input of answers(step)) {
      if (input.disabled) continue;
      const issue = validate?.(input, step);
      if (issue) return issue;
      if (!input.validity.valid) return input.validationMessage;
      if (input.required && !input.value.trim()) return "Enter an answer to continue.";
    }
    return validateStep?.(step) || "";
  }
  function advance() {
    if (paused()) return;
    const active = render();
    const index = active.indexOf(current);
    const following = nextStep?.(current, active) || active[index + 1];
    if (!following) return;
    const issue = problem(current);
    if (issue) {
      error.textContent = issue;
      return;
    }
    show(following);
  }
  function previous() {
    if (paused()) return;
    const active = render();
    const prior = backStep?.(current, active) || active[active.indexOf(current) - 1];
    if (prior) show(prior, { backwards: true });
  }
  back.addEventListener("click", previous);
  next.addEventListener("click", advance);
  form.addEventListener("input", event => {
    if (event.target.closest("form") !== form) return;
    error.textContent = "";
    render();
  });
  form.addEventListener("keydown", event => {
    if (event.target.closest("form") !== form || event.key !== "Enter" || event.isComposing ||
        event.target.matches("textarea") || !event.target.matches(TYPING)) return;
    if (event.target.type === "date" && !event.target.validity.valid) return;
    event.preventDefault();
    if (enterSubmits && next.hidden) form.requestSubmit(submit);
    else advance();
  });
  form.addEventListener("submit", event => {
    if (event.target !== form) return;
    const active = render();
    if (!paused() && current && current === active.at(-1)) {
      const invalid = active.find(step => problem(step));
      if (!invalid) return;
      show(invalid);
      error.textContent = problem(invalid);
    } else advance();
    event.preventDefault();
    event.stopImmediatePropagation();
  }, true);
  // Start away from the viewport edge so browser history gestures still work.
  form.addEventListener("touchstart", event => {
    const point = event.touches[0];
    touch = event.touches.length === 1 && event.target.closest("form") === form &&
      event.target.closest('[data-question-current="true"]') === current &&
      !event.target.closest("input, select, textarea, button, a, summary") &&
      point.clientX > 30 && point.clientX < view.innerWidth - 30 ? point : null;
  }, { passive: true });
  form.addEventListener("touchcancel", () => { touch = null; });
  form.addEventListener("touchend", event => {
    if (!touch) return;
    const point = event.changedTouches[0];
    const dx = point.clientX - touch.clientX, dy = point.clientY - touch.clientY;
    touch = null;
    if (Math.abs(dx) < 50 || Math.abs(dx) < 1.5 * Math.abs(dy)) return;
    if (dx < 0) advance();
    else previous();
  }, { passive: true });
  show(undefined, { focus: false });
  return {
    refresh() { render(); choices(current); },
    goTo(selector, options) { show(selector && form.querySelector(selector), options); },
  };
}

export function positivePrice(value) {
  return /^[0-9]{1,7}(?:\.[0-9]{1,2})?$/.test(value) && /[1-9]/.test(value);
}

export function missingAnswer(value) {
  return ["", "-", "N/A", "NA", "NONE", "NULL", "—"].includes(value.trim().toUpperCase());
}

export function showAnswers(list, entries, onEdit) {
  list.replaceChildren();
  for (const [label, value, key] of entries) {
    const term = list.ownerDocument.createElement("dt");
    const description = list.ownerDocument.createElement("dd");
    term.textContent = label;
    if (key && onEdit) {
      const edit = list.ownerDocument.createElement("button"), arrow = list.ownerDocument.createElement("span");
      edit.type = "button"; edit.className = "answer-edit"; edit.setAttribute("aria-label", `Edit ${label}`);
      edit.setAttribute("aria-description", value);
      arrow.textContent = "›"; arrow.setAttribute("aria-hidden", "true");
      edit.append(value, arrow);
      edit.addEventListener("click", () => onEdit(key));
      description.append(edit);
    } else description.textContent = value;
    list.append(term, description);
  }
}
