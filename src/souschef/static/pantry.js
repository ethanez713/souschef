// A typed amount is saved when the cook moves on from the amount boxes: elsewhere on the
// page, along a link, to another app, or off the page. Going from box to box saves nothing
// yet, because the reply replaces the list and would close the phone's keyboard.
(function () {
  var pressing = false;
  var saving = false;
  var leavingTo = "";
  var refused = false;
  var sent = {};
  var pause = 0;

  function pantryList() {
    return document.getElementById("pantry-list");
  }

  function amountForms() {
    var list = pantryList();
    return list ? Array.prototype.slice.call(list.querySelectorAll("form.item")) : [];
  }

  function amountBox(form) {
    return form.querySelector("input.qty");
  }

  function isAmountForm(element) {
    var list = pantryList();
    return Boolean(list && element.matches && element.matches("form.item") && list.contains(element));
  }

  function typedInto(form) {
    var box = amountBox(form);
    return !box.disabled && (box.value !== box.defaultValue || box.validity.badInput);
  }

  function packed(form) {
    var id = form.getAttribute("action").split("/")[2];
    return [id, amountBox(form).value, form.querySelector('input[name="unit"]').value].join("|");
  }

  function addHidden(form, name, value) {
    var input = document.createElement("input");
    input.type = "hidden";
    input.name = name;
    input.value = value;
    form.appendChild(input);
  }

  function restoreEmptied() {
    amountForms().forEach(function (form) {
      var box = amountBox(form);
      if (box !== document.activeElement && !box.value && !box.validity.badInput) {
        box.value = box.defaultValue;
      }
    });
  }

  function inAmountControls() {
    var controls = document.activeElement && document.activeElement.closest(".list-row-trail");
    return Boolean(controls && isAmountForm(controls.closest("form") || controls));
  }

  function keepUndo(list, searched) {
    document.querySelectorAll("#main > [data-toast]").forEach(function (old) { old.remove(); });
    var message = list.querySelector("[data-toast]");
    if (searched && message) list.before(message);
  }

  function save() {
    var typed = amountForms().filter(typedInto);
    if (typed.length) typed[0].requestSubmit();
  }

  function saveOnceMovedOn() {
    if (pressing || saving || inAmountControls()) return;
    restoreEmptied();
    save();
  }

  // Long enough for the click that follows a press to land on what was pressed.
  function moveOnSoon() {
    clearTimeout(pause);
    pause = setTimeout(saveOnceMovedOn, 50);
  }

  function saveAndFollow(href, typed) {
    var first = typed[0];
    addHidden(first, "leaving_to", href);
    typed.slice(1).forEach(function (form) { addHidden(first, "also", packed(form)); });
    saving = true;
    first.submit();
  }

  function followedLink(event) {
    if (event.defaultPrevented || event.button || event.metaKey || event.ctrlKey || event.shiftKey) return null;
    var link = event.target.closest && event.target.closest("a[href]");
    if (!link || link.target || link.origin !== location.origin) return null;
    var samePage = link.pathname === location.pathname && link.search === location.search;
    return samePage && link.hash ? null : link;
  }

  document.addEventListener("pointerdown", function () { pressing = true; }, true);
  ["pointerup", "pointercancel"].forEach(function (name) {
    document.addEventListener(name, function () { pressing = false; moveOnSoon(); }, true);
  });
  document.addEventListener("focusout", moveOnSoon);

  document.addEventListener("click", function (event) {
    var link = followedLink(event);
    if (!link || refused) return;
    var href = link.pathname + link.search + link.hash;
    if (saving) {
      event.preventDefault();
      leavingTo = href;
      return;
    }
    restoreEmptied();
    var typed = amountForms().filter(typedInto);
    if (!typed.length) return;
    event.preventDefault();
    var unreadable = typed.find(function (form) { return !amountBox(form).checkValidity(); });
    if (unreadable) amountBox(unreadable).reportValidity();
    else saveAndFollow(href, typed);
  });

  document.addEventListener("visibilitychange", function () {
    if (document.visibilityState === "hidden" && !saving) save();
  });

  window.addEventListener("pagehide", function () {
    var typed = amountForms().filter(typedInto).filter(function (form) {
      return amountBox(form).checkValidity();
    });
    if (saving || !typed.length) return;
    saving = true;
    var body = new FormData(typed[0]);
    typed.slice(1).forEach(function (form) { body.append("also", packed(form)); });
    navigator.sendBeacon(typed[0].getAttribute("action"), body);
  });

  window.addEventListener("pageshow", function (event) {
    if (event.persisted) location.reload();
  });

  document.addEventListener("htmx:configRequest", function (event) {
    var ticked = event.detail.elt;
    if (!isAmountForm(ticked)) return;
    var others = amountForms().filter(function (form) { return form !== ticked && typedInto(form); });
    var unreadable = others.find(function (form) { return !amountBox(form).checkValidity(); });
    if (unreadable) {
      event.preventDefault();
      amountBox(unreadable).reportValidity();
      return;
    }
    others.forEach(function (form) { event.detail.formData.append("also", packed(form)); });
    sent = {};
    others.concat(ticked).forEach(function (form) {
      sent[form.getAttribute("action")] = amountBox(form).value;
    });
  });

  document.addEventListener("htmx:beforeRequest", function (event) {
    if (!isAmountForm(event.target)) return;
    saving = true;
    // The Undo message sits where the phone's keyboard would cover it.
    if (document.activeElement === amountBox(event.target)) document.activeElement.blur();
    // htmx says nothing about a finished request whose row a search has since replaced.
    var xhr = event.detail.xhr;
    xhr.addEventListener("loadend", function () { finishedSaving(xhr); });
  });

  document.addEventListener("htmx:beforeSwap", function (event) {
    var list = pantryList();
    if (event.detail.target !== list || !event.detail.shouldSwap) return;
    var stillTyping = amountForms().filter(function (form) {
      return typedInto(form) && amountBox(form).value !== sent[form.getAttribute("action")];
    }).map(function (form) {
      return [form.getAttribute("action"), amountBox(form).value];
    });
    var sheet = saving && list.querySelector("dialog[open]");
    var request = event.detail.requestConfig;
    var searched = request.verb === "get";
    keepUndo(list, searched);
    list.addEventListener("htmx:afterSwap", function () {
      stillTyping.forEach(function (kept) {
        var form = list.querySelector('form.item[action="' + kept[0] + '"]');
        if (form) amountBox(form).value = kept[1];
      });
      var reopened = sheet && document.getElementById(sheet.id);
      if (reopened) reopened.showModal();
      var problem = list.querySelector(".notice.bad");
      if (problem) problem.scrollIntoView({ block: "center" });
      var search = document.querySelector('input[name="q"][hx-get="/pantry"]');
      if (!searched && search.value !== (request.parameters.q || "")) {
        window.htmx.trigger(search, "search");
      }
    }, { once: true });
  });

  function finishedSaving(xhr) {
    saving = false;
    refused = xhr.status !== 200;
    sent = {};
    var onward = leavingTo;
    leavingTo = "";
    if (refused) {
      showToast("Not saved. The amount is still in its box.");
      return;
    }
    if (onward && !pantryList().querySelector(".notice.bad")) {
      location.href = withSaved(onward, xhr.responseURL);
      return;
    }
    moveOnSoon();
  }

  function withSaved(href, answeredFrom) {
    var changed = new URL(answeredFrom, location.origin).searchParams.get("changed");
    var target = new URL(href, location.origin);
    if (changed) target.searchParams.set("saved", changed);
    return target.pathname + target.search + target.hash;
  }
})();
