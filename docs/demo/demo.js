"use strict";

const byId = id => document.getElementById(id);
const input = byId("amount");
const narrow = matchMedia("(max-width: 845px)");

function setStep(id, label, active, complete) {
  const item = byId(id);
  if (active) item.setAttribute("aria-current", "step");
  else item.removeAttribute("aria-current");
  item.classList.toggle("complete", complete);
  item.firstElementChild.innerHTML = complete
    ? '<svg aria-hidden="true"><use href="#tick"/></svg>'
    : label;
}

function showForm(expanded) {
  byId("custom").hidden = !expanded;
  byId("other").setAttribute("aria-expanded", String(expanded));
  byId("error").textContent = "";
  input.removeAttribute("aria-invalid");
  if (expanded) input.focus();
}

function goTo(id) {
  const target = byId(id);
  target.focus({preventScroll: true});
  if (narrow.matches || target.getBoundingClientRect().bottom > innerHeight ||
      target.getBoundingClientRect().top < 0) {
    target.scrollIntoView({block: "center"});
  }
}

function update(volume = "", finished = false) {
  const ready = Boolean(volume);
  const label = volume + " л";
  showForm(false);
  setStep("review", "2", !ready, ready);
  setStep("confirm", "3", ready && !finished, finished);
  byId("draft").classList.toggle("ready", ready);
  byId("question").hidden = finished;
  byId("choices").hidden = ready;
  byId("reply").hidden = !ready || finished;
  byId("response").hidden = !ready;
  byId("answer").textContent = ready ? label : "";
  byId("result").textContent = finished
    ? "Черновик подтверждён. В демо данные остаются в браузере."
    : "Объём учтён. Проверьте черновик и подтвердите передачу в 1С.";
  byId("status").textContent = finished ? "Подтверждён" : ready ? "Всё заполнено" : "1 уточнение";
  byId("litres").textContent = ready ? label : "Уточнить объём";
  byId("edit").setAttribute("aria-label", finished ? label : ready ? "Изменить объём масла, " + label : "Уточнить объём масла");
  byId("edit").querySelector("use").setAttribute("href", finished ? "#tick" : ready ? "#pen" : "#alert");
  byId("edit").disabled = finished;
  byId("submit").hidden = finished;
  byId("submit").disabled = !ready || finished;
  byId("done").hidden = !finished;
  input.value = volume;
}

function answer(volume) {
  update(volume.replace(".", ","));
  goTo("draft-title");
  if (byId("submit").getBoundingClientRect().bottom > innerHeight) {
    byId("draft").scrollIntoView({block: "center"});
  }
}

for (const choice of document.querySelectorAll("[data-volume]")) {
  choice.addEventListener("click", () => answer(choice.dataset.volume));
}
byId("other").addEventListener("click", () => showForm(byId("custom").hidden));
byId("custom").addEventListener("submit", event => {
  event.preventDefault();
  const value = input.value.trim().replace(",", ".");
  if (!/^\d{1,13}(?:\.\d{1,12})?$/.test(value) || Number(value) <= 0) {
    byId("error").textContent = "Введите число больше нуля, например 4,2.";
    input.setAttribute("aria-invalid", "true");
    input.focus();
    return;
  }
  answer(value.replace(/^0+(?=\d)/, "").replace(/(\.\d*?)0+$/, "$1").replace(/\.$/, ""));
});
byId("edit").addEventListener("click", () => {
  const previous = input.value;
  update();
  if (previous) {
    input.value = previous;
    showForm(true);
    input.select();
    goTo("amount");
  } else {
    document.querySelector("[data-volume]").focus();
    byId("question").scrollIntoView({block: "nearest"});
  }
});
byId("submit").addEventListener("click", () => {
  if (byId("submit").disabled) return;
  update(input.value, true);
  goTo("done");
});
byId("reset").addEventListener("click", () => {
  update();
  window.scrollTo(0, 0);
});
update();
