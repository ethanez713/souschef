// Taps on − and + count at once and are sent together, so quick taps are not lost to the
// save in between. `data-stay` saves in place; without it the page reloads at the new size.
(function () {
  var PAUSE_MS = 450;
  var saving = Promise.resolve();
  var waiting = null;

  function send() {
    var form = waiting.form;
    var servings = waiting.servings;
    clearTimeout(waiting.timer);
    waiting = null;
    if (!form.hasAttribute("data-stay") && document.visibilityState === "visible") {
      var field = document.createElement("input");
      field.type = "hidden";
      field.name = "servings";
      field.value = String(servings);
      form.appendChild(field);
      form.submit();
      return;
    }
    saving = saving.then(function () {
      return fetch(form.action, {
        method: "POST",
        body: new URLSearchParams({ servings: String(servings) }),
        redirect: "manual",
        keepalive: true,
      });
    }).then(function (response) {
      if (response.type !== "opaqueredirect" && !response.ok) throw new Error("not saved");
    }).catch(function () {
      form.querySelector(".stepper-label").textContent = "not saved, no connection";
    });
  }

  document.addEventListener("click", function (event) {
    var button = event.target.closest && event.target.closest("form[data-servings] .stepper-btn");
    if (!button) return;
    event.preventDefault();
    var form = button.closest("form");
    if (waiting && waiting.form !== form) send();
    var shown = form.querySelector(".num");
    var most = Number(form.getAttribute("data-servings"));
    var next = Number(shown.textContent) + Number(button.getAttribute("data-by"));
    if (next < 1 || next > most) return;
    shown.textContent = String(next);
    form.querySelector(".stepper-label").textContent = "servings";
    form.querySelectorAll(".stepper-btn").forEach(function (each) {
      var value = next + Number(each.getAttribute("data-by"));
      each.value = String(value);
      each.disabled = value < 1 || value > most;
    });
    if (waiting) clearTimeout(waiting.timer);
    waiting = { form: form, servings: next, timer: setTimeout(send, PAUSE_MS) };
  });

  window.addEventListener("pagehide", function () {
    if (waiting) send();
  });
})();
