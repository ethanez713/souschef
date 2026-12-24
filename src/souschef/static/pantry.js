(function () {
  function amountBox(form) {
    return form.querySelector("input.qty");
  }

  function typedInto(form) {
    var box = amountBox(form);
    return box && box.value !== box.defaultValue;
  }

  document.addEventListener("htmx:configRequest", function (event) {
    var ticked = event.detail.elt;
    var list = document.getElementById("pantry-list");
    if (!list || !ticked.matches || !ticked.matches("form.item") || !list.contains(ticked)) return;
    var others = Array.prototype.filter.call(list.querySelectorAll("form.item"), function (form) {
      return form !== ticked && typedInto(form);
    });
    var unreadable = others.find(function (form) { return !amountBox(form).checkValidity(); });
    if (unreadable) {
      event.preventDefault();
      amountBox(unreadable).reportValidity();
      return;
    }
    others.forEach(function (form) {
      var id = form.getAttribute("action").split("/")[2];
      var unit = form.querySelector('input[name="unit"]').value;
      event.detail.formData.append("also", [id, amountBox(form).value, unit].join("|"));
    });
  });
})();
