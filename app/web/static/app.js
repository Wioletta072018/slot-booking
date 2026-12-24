(function () {
  "use strict";

  try {
    var zone = Intl.DateTimeFormat().resolvedOptions().timeZone;
    var known = document.cookie.split("; ").some(function (c) {
      return c.indexOf("sb_tz=") === 0;
    });
    if (zone && /^[A-Za-z0-9_+\-\/]{1,100}$/.test(zone)) {
      document.cookie =
        "sb_tz=" + zone + "; path=/; max-age=31536000; samesite=lax" +
        (location.protocol === "https:" ? "; secure" : "");
      if (!known && document.documentElement.getAttribute("data-tz") !== zone) {
        location.reload();
        return;
      }
    }
  } catch (e) {
    // No Intl or no cookies: times stay in the server's default zone.
  }

  document.addEventListener("submit", function (event) {
    var form = event.target;
    var question = form.getAttribute("data-confirm");
    if (question && !window.confirm(question)) {
      event.preventDefault();
      return;
    }
    if (form.hasAttribute("data-once")) {
      if (form.getAttribute("data-sent")) {
        event.preventDefault();
        return;
      }
      form.setAttribute("data-sent", "1");
      var button = form.querySelector("button[type=submit]");
      if (button) {
        window.setTimeout(function () {
          button.disabled = true;
        }, 0);
      }
    }
  });
})();
