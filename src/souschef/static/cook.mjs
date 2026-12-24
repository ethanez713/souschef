import { serverAnswers } from "/static/list-sync.js";
import { editAmount, scaleServings } from "./scale.mjs";

var MAX_SERVINGS = 50;

function formatAmount(value) {
  var number = Number(value);
  if (!isFinite(number)) return "";
  return String(Math.round(number * 100) / 100);
}

var EIGHTHS = ["", "⅛", "¼", "⅜", "½", "⅝", "¾", "⅞"];
var THIRDS = ["", "⅓", "⅔"];

function kitchenNumber(amount) {
  var whole = Math.floor(amount + 1e-9);
  var part = amount - whole;
  for (var marks of [EIGHTHS, THIRDS]) {
    var size = marks.length;
    var step = Math.round(part * size);
    if (step > 0 && step < size && Math.abs(part - step / size) < 0.01) return (whole || "") + marks[step];
  }
  return formatAmount(amount);
}

function kitchenText(amount, node) {
  var unit = node.getAttribute(amount > 1 ? "data-many" : "data-one") || "";
  return (kitchenNumber(amount) + " " + unit).trim();
}

function scaleRecipeText(servings) {
  var made = Number(document.querySelector("[data-cook]").getAttribute("data-recipe-servings"));
  var scale = made > 0 ? servings / made : 1;
  document.querySelectorAll("[data-lead]").forEach(function (node) {
    node.textContent = kitchenNumber(Number(node.getAttribute("data-lead")) * scale);
  });
  document.querySelectorAll("[data-times]").forEach(function (node) {
    node.hidden = scale === 1;
    node.textContent = "× " + kitchenNumber(scale);
  });
  document.querySelectorAll("[data-proposed]").forEach(function (node) {
    node.value = String(Number(node.getAttribute("data-per")) * servings);
  });
}

function readState() {
  var input = document.querySelector("[data-servings-input]");
  var lines = [];
  document.querySelectorAll("[data-line]").forEach(function (node) {
    lines.push({
      id: node.getAttribute("data-line"),
      amount: Number(node.getAttribute("data-amount")),
      perServing: Number(node.getAttribute("data-per")),
      edited: node.getAttribute("data-edited") === "1",
    });
  });
  return { servings: Number(input && input.value), lines: lines };
}

function writeState(state, keep) {
  var input = document.querySelector("[data-servings-input]");
  if (input) input.value = String(state.servings);
  var shown = document.querySelector("[data-servings]");
  if (shown) shown.textContent = String(state.servings);
  scaleRecipeText(state.servings);
  state.lines.forEach(function (line) {
    var node = document.querySelector('[data-line="' + line.id + '"]');
    if (node) {
      node.textContent = kitchenText(line.amount, node);
      node.setAttribute("data-amount", String(line.amount));
      if (typeof line.perServing === "number") node.setAttribute("data-per", String(line.perServing));
      if (line.edited) node.setAttribute("data-edited", "1");
    }
    var qty = document.querySelector('[data-qty="' + line.id + '"]');
    if (qty && qty !== keep) qty.value = formatAmount(line.amount);
  });
}

function holdWakeLock() {
  if (!navigator.wakeLock || typeof navigator.wakeLock.request !== "function") return;
  function request() {
    if (document.visibilityState !== "visible") return;
    try {
      navigator.wakeLock.request("screen").catch(function () {});
    } catch (err) {
      return;
    }
  }
  request();
  document.addEventListener("visibilitychange", request);
}

function useInstead(slot, food) {
  var query = new URLSearchParams({ food: food, servings: String(readState().servings) });
  fetch(location.pathname + "/swap/" + slot + "?" + query).then(function (response) {
    if (!response.ok) throw new Error("no answer");
    return response.text();
  }).then(function (html) {
    var fresh = new DOMParser().parseFromString(html, "text/html");
    ["cook-amount-", "cook-slot-"].forEach(function (part) {
      var node = document.importNode(fresh.getElementById(part + slot), true);
      document.getElementById(part + slot).replaceWith(node);
      window.htmx.process(node);
    });
  }).catch(function () {
    var button = document.querySelector("#cook-slot-" + slot + " .controls button");
    if (button) button.textContent = "No connection";
  });
}

if (document.querySelector("[data-cook]")) {
  holdWakeLock();
  document.addEventListener("change", function (event) {
    var picked = event.target.closest("[data-swap]");
    if (picked) useInstead(picked.getAttribute("data-swap"), event.target.value);
  });
  document.addEventListener("click", function (event) {
    var back = event.target.closest("[data-swap-back]");
    if (back) useInstead(back.getAttribute("data-swap-back"), "");
    var step = event.target.closest("[data-step]");
    if (!step) return;
    event.preventDefault();
    var state = readState();
    var next = state.servings + Number(step.getAttribute("data-step"));
    if (next < 1 || next > MAX_SERVINGS) return;
    writeState(scaleServings(state, next));
  });
  document.addEventListener("input", function (event) {
    var qty = event.target.closest("[data-qty]");
    if (!qty) return;
    writeState(editAmount(readState(), qty.getAttribute("data-qty"), qty.value), qty);
  });
  var form = document.getElementById("cook-form");
  if (form) {
    // Posting with no signal would swap this page, and the amounts typed into it, for the
    // browser's error page.
    var notice = document.getElementById("cook-offline");
    var stage = "idle";
    window.addEventListener("pageshow", function () { stage = "idle"; });
    form.addEventListener("submit", function (event) {
      if (stage !== "connected") {
        event.preventDefault();
        if (stage !== "idle") return;
        stage = "asking";
        serverAnswers(function (url, options) { return fetch(url, options); }).then(function (up) {
          notice.hidden = up;
          stage = up ? "connected" : "idle";
          if (up) form.requestSubmit(event.submitter);
          else notice.scrollIntoView({ block: "center" });
        });
        return;
      }
      stage = "sent";
      var state = readState();
      writeState(state);
      // An untouched box is left out, so the pantry loses the exact amount and not the rounded one.
      state.lines.forEach(function (line) {
        var qty = form.querySelector('[data-qty="' + line.id + '"]');
        if (qty && !line.edited) qty.disabled = true;
      });
    });
  }
}
