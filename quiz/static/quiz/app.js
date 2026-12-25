(function () {
  var root = document.documentElement;

  // ---- theme toggle ----
  var toggle = document.getElementById("theme-toggle");
  var themeMeta = document.querySelector('meta[name="theme-color"]');
  function paintTheme() {
    var dark = root.dataset.theme === "dark";
    if (toggle) toggle.setAttribute("aria-label", dark ? "Switch to light theme" : "Switch to dark theme");
    if (themeMeta) themeMeta.content = dark ? "#0a0a0a" : "#ffffff";
  }
  if (toggle) {
    toggle.addEventListener("click", function () {
      var next = root.dataset.theme === "dark" ? "light" : "dark";
      root.dataset.theme = next;
      try { localStorage.setItem("zenox-theme", next); } catch (e) {}
      paintTheme();
    });
  }
  paintTheme();

  // ---- mobile menu: a disclosure under the bar ----
  var navToggle = document.getElementById("nav-toggle");
  var navMenu = document.getElementById("nav-menu");
  if (navToggle && navMenu) {
    var setMenu = function (open, refocus) {
      navMenu.classList.toggle("open", open);
      navToggle.setAttribute("aria-expanded", String(open));
      if (refocus) navToggle.focus();
    };
    navToggle.addEventListener("click", function () {
      setMenu(navToggle.getAttribute("aria-expanded") !== "true", false);
    });
    navMenu.addEventListener("click", function (e) {
      if (e.target.closest("a")) setMenu(false, false);
    });
    document.addEventListener("keydown", function (e) {
      if (e.key === "Escape" && navToggle.getAttribute("aria-expanded") === "true") setMenu(false, true);
    });
    document.addEventListener("click", function (e) {
      if (navToggle.getAttribute("aria-expanded") === "true" && !e.target.closest(".nav")) setMenu(false, false);
    });
  }

  // ---- countdowns, driven by the server clock ----
  // Back/Forward can show this page from the browser's cache and run this script
  // again. data-now is then the server time of the first visit, so every clock
  // would show too much time left. Fetch the page again instead.
  try {
    var nav = performance.getEntriesByType("navigation")[0];
    if (nav && nav.type === "back_forward" && nav.transferSize === 0 && document.querySelector("[data-countdown]")) {
      location.reload();
      return;
    }
  } catch (e) {}
  var offset = Number(document.body.dataset.now) - Date.now();
  function now() { return Date.now() + offset; }
  function fmt(ms) {
    var s = Math.max(0, Math.ceil(ms / 1000));
    var h = Math.floor(s / 3600), m = Math.floor((s % 3600) / 60), sec = s % 60;
    var mm = String(m).padStart(2, "0"), ss = String(sec).padStart(2, "0");
    if (h >= 24) return Math.floor(h / 24) + "d " + (h % 24) + "h";
    return h ? h + ":" + mm + ":" + ss : mm + ":" + ss;
  }
  // Time is up or the attempt is over: nothing may stand between the form and the server.
  function closeSubmitDialog() {
    var d = document.getElementById("submit-dialog");
    if (d && d.open) d.close();
  }
  // The token in the form goes stale when the student logs in again in another
  // tab; the cookie is always current. Used by the submits the script sends itself.
  function freshenToken(f) {
    var m = document.cookie.match(/(?:^|;\s*)csrftoken=([^;]+)/);
    var field = f.querySelector("[name=csrfmiddlewaretoken]");
    if (m && field) field.value = decodeURIComponent(m[1]);
  }
  var clocks = Array.prototype.slice.call(document.querySelectorAll("[data-countdown]"));
  var fired = false;
  // Spoken time warnings for the quiz clock. The clock itself stays silent
  // (role=timer), so a screen reader hears three short notices, not every second.
  var announce = document.getElementById("time-announce");
  var marks = [[300, "5 minutes left"], [60, "1 minute left"], [10, "10 seconds left"]];
  var lastSecs = null;
  function tick() {
    clocks.forEach(function (el) {
      var left = Number(el.dataset.countdown) - now();
      var text = fmt(left);
      if (el.textContent !== text) el.textContent = text;
      if (el.dataset.lowAt) {
        el.classList.toggle("low", left <= Number(el.dataset.lowAt) * 1000);
        if (announce) {
          var secs = Math.ceil(left / 1000);
          if (lastSecs !== null) {
            marks.forEach(function (m) {
              if (lastSecs > m[0] && secs <= m[0]) announce.textContent = m[1];
            });
          }
          lastSecs = secs;
        }
      }
      if (left <= 0 && !fired && el.dataset.onZero) {
        fired = true;
        if (el.dataset.onZero === "reload") setTimeout(function () { location.reload(); }, 800);
        if (el.dataset.onZero === "submit") {
          var form = document.getElementById("quiz-form");
          if (form) { form.dataset.auto = "1"; closeSubmitDialog(); freshenToken(form); form.submit(); }
        }
      }
    });
  }
  if (clocks.length) { tick(); setInterval(tick, 250); }

  // ---- live-refreshing regions (leaderboards) ----
  var live = document.querySelector("[data-live]");
  if (live) {
    var liveNote = document.getElementById("live-note");
    var liveNoteText = liveNote ? liveNote.textContent : "";
    var liveStatus = document.createElement("p");
    liveStatus.className = "sr-only";
    liveStatus.setAttribute("role", "status");
    live.parentNode.insertBefore(liveStatus, live);
    var lastSpoken = 0;
    setInterval(function () {
      if (document.hidden) return;
      fetch(location.href, { headers: { "X-Requested-With": "fetch" } })
        .then(function (r) {
          if (!r.ok) throw new Error("bad response");
          return r.text();
        })
        .then(function (html) {
          if (liveNote) liveNote.textContent = liveNoteText;
          var fresh = new DOMParser().parseFromString(html, "text/html").querySelector("[data-live]");
          if (!fresh || fresh.innerHTML === live.innerHTML) return;
          live.innerHTML = fresh.innerHTML;
          // Tell screen readers the board moved, at most twice a minute.
          var summary = live.querySelector("[data-live-summary]");
          if (summary && Date.now() - lastSpoken > 30000) {
            lastSpoken = Date.now();
            liveStatus.textContent = "Leaderboard updated. " + summary.getAttribute("data-live-summary");
          }
        })
        .catch(function () {
          if (liveNote) liveNote.textContent = "Can't reach the server. Trying again…";
        });
    }, 5000);
  }

  // ---- forms: small helpers for the sign-up and log-in fields ----
  Array.prototype.forEach.call(document.querySelectorAll('input[type="email"], input[name="username"]'), function (el) {
    el.setAttribute("inputmode", "email");
    el.setAttribute("autocapitalize", "none");
    el.setAttribute("autocorrect", "off");
    el.setAttribute("spellcheck", "false");
  });
  // Password fields get an eye button that shows or hides what was typed.
  var EYE = '<svg class="icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true" focusable="false"><path d="M2 12s3.6-7 10-7 10 7 10 7-3.6 7-10 7S2 12 2 12z"/><circle cx="12" cy="12" r="3"/></svg>';
  var EYE_OFF = '<svg class="icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true" focusable="false"><path d="M10.6 5.1A10.6 10.6 0 0 1 12 5c6.4 0 10 7 10 7a17.6 17.6 0 0 1-3.2 4.1M6.5 6.6C3.6 8.5 2 12 2 12s3.6 7 10 7a9.8 9.8 0 0 0 5.4-1.6M9.9 9.9a3 3 0 0 0 4.2 4.2M3 3l18 18"/></svg>';
  function addEye(el, what) {
    var box = document.createElement("div");
    box.className = "pw";
    el.parentNode.insertBefore(box, el);
    box.appendChild(el);
    var btn = document.createElement("button");
    btn.type = "button";
    btn.className = "reveal";
    btn.innerHTML = EYE;
    btn.setAttribute("aria-label", "Show " + what);
    btn.addEventListener("click", function () {
      var show = el.type === "password";
      el.type = show ? "text" : "password";
      btn.innerHTML = show ? EYE_OFF : EYE;
      btn.setAttribute("aria-label", (show ? "Hide " : "Show ") + what);
    });
    box.appendChild(btn);
  }
  // A new password is typed twice, so a slip of the finger is caught before the
  // account is made. The second field has no name: it is checked here and never sent.
  function addConfirm(el) {
    var first = el.closest(".field");
    var form = el.form;
    if (!first || !form || el.matches(":disabled")) return;
    var field = document.createElement("div");
    field.className = "field";
    var label = document.createElement("label");
    label.htmlFor = el.id + "_confirm";
    label.textContent = "Confirm password";
    var again = document.createElement("input");
    again.type = "password";
    again.id = el.id + "_confirm";
    again.autocomplete = "new-password";
    var err = document.createElement("span");
    err.className = "err";
    err.id = again.id + "_error";
    err.setAttribute("role", "alert");
    err.hidden = true;
    err.innerHTML = '<svg class="icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.25" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true" focusable="false"><circle cx="12" cy="12" r="10"/><path d="M12 8v4M12 16h.01"/></svg><span>The two passwords are not the same.</span>';
    field.appendChild(label);
    field.appendChild(again);
    field.appendChild(err);
    first.parentNode.insertBefore(field, first.nextSibling);
    addEye(again, "password again");
    function mark(bad) {
      err.hidden = !bad;
      if (bad) {
        again.setAttribute("aria-invalid", "true");
        again.setAttribute("aria-describedby", err.id);
      } else {
        again.removeAttribute("aria-invalid");
        again.removeAttribute("aria-describedby");
      }
    }
    function clear() { if (!err.hidden && again.value === el.value) mark(false); }
    again.addEventListener("input", clear);
    el.addEventListener("input", clear);
    // On the form itself, so it runs before the "working…" handler on the document.
    form.addEventListener("submit", function (e) {
      var by = e.submitter;
      // "Send a new code" and "Change details" send no password.
      if (by && by.name === "action" && by.value !== "verify") return;
      if (again.value === el.value) return;
      e.preventDefault();
      mark(true);
      again.focus();
    });
  }
  Array.prototype.forEach.call(document.querySelectorAll('.field input[type="password"]'), function (el) {
    var isNew = el.getAttribute("autocomplete") === "new-password";
    addEye(el, "password");
    if (isNew) addConfirm(el);
  });
  // After a failed submit, put the cursor in the first field that needs fixing.
  var firstBad = document.querySelector('.field [aria-invalid="true"]');
  if (firstBad) firstBad.focus();

  // Stop double submits: the button shows it is working until the next page loads.
  function busy(form) {
    var btn = form.querySelector('button[type="submit"]');
    if (!btn || btn.disabled) return;
    btn.dataset.label = btn.textContent;
    setTimeout(function () {
      btn.disabled = true;
      btn.textContent = btn.dataset.busyLabel || btn.dataset.label;
    }, 0);
  }
  document.addEventListener("submit", function (e) {
    if (e.defaultPrevented || e.target.id === "quiz-form") return;
    busy(e.target);
  });
  window.addEventListener("pageshow", function (e) {
    if (!e.persisted) return;
    Array.prototype.forEach.call(document.querySelectorAll('button[type="submit"][disabled]'), function (btn) {
      btn.disabled = false;
      if (btn.dataset.label) btn.textContent = btn.dataset.label;
    });
  });

  // ---- taking a quiz: autosave + progress + submit confirm ----
  var form = document.getElementById("quiz-form");
  if (form) {
    var total = Number(form.dataset.total);
    var bar = document.getElementById("progress-bar");
    var count = document.getElementById("answered-count");
    var status = document.getElementById("save-status");
    var alertBox = document.getElementById("save-alert");
    var csrf = form.querySelector("[name=csrfmiddlewaretoken]").value;
    var pending = {};      // question id -> choice id still to be confirmed by the server
    var inFlight = 0;
    var failing = false;
    var blocked = "";      // "login" or "reload" when the server refused a save for that reason
    var leaving = false;

    function answered() { return form.querySelectorAll("input[type=radio]:checked").length; }
    var jump = document.getElementById("jump-unanswered");
    var submitBtn = form.querySelector('button[type="submit"]');
    function paint() {
      var n = answered();
      if (count) count.textContent = n;
      if (bar) bar.style.transform = "scaleX(" + (total ? n / total : 0) + ")";
      if (jump) {
        var done = n >= total;
        jump.classList.toggle("done", done);
        var hint = done ? "Go to the Submit answers button" : "Go to the next unanswered question";
        jump.title = hint;
        var sr = jump.querySelector(".sr-only");
        if (sr) sr.textContent = ". " + hint;
      }
    }
    // The first question with nothing picked, or null when every one has an answer.
    function firstUnanswered() {
      var sets = form.querySelectorAll("fieldset.question");
      for (var i = 0; i < sets.length; i++) {
        if (!sets[i].querySelector("input[type=radio]:checked")) return sets[i];
      }
      return null;
    }
    function goToUnanswered() {
      var calm = window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches;
      var target = firstUnanswered();
      var el = target || submitBtn;
      if (!el) return;
      el.scrollIntoView({ behavior: calm ? "auto" : "smooth", block: target ? "start" : "center" });
      var focusOn = target ? target.querySelector("input[type=radio]") : submitBtn;
      if (focusOn) focusOn.focus({ preventScroll: true });
      if (target) {
        target.classList.add("flash");
        setTimeout(function () { target.classList.remove("flash"); }, 1600);
      }
    }
    if (jump) jump.addEventListener("click", goToUnanswered);
    function paintSave() {
      var waiting = Object.keys(pending).length > 0;
      if (alertBox) {
        var on = failing && waiting;
        // Which strip to show: logged out, page out of date, or plain "not saved yet".
        var kind = !on ? "" : blocked || "offline";
        if (kind !== (alertBox.dataset.kind || "")) {
          alertBox.dataset.kind = kind;
          alertBox.classList.toggle("on", on);
          alertBox.querySelector("span").textContent =
            kind === "login" ? alertBox.dataset.loginMessage
            : kind === "reload" ? alertBox.dataset.reloadMessage
            : kind ? alertBox.dataset.message : "";
          var link = alertBox.querySelector("a");
          if (link) {
            link.hidden = !(kind === "login" || kind === "reload");
            if (kind === "login") { link.href = alertBox.dataset.loginUrl; link.target = "_blank"; link.textContent = "Log in again (opens a new tab)"; }
            if (kind === "reload") { link.href = location.pathname; link.removeAttribute("target"); link.textContent = "Reload the page"; }
          }
        }
      }
      if (!status) return;
      status.classList.toggle("saving", inFlight > 0 && !failing);
      status.classList.toggle("failed", failing && waiting);
      if (failing && waiting) status.textContent = "Not saved";
      else if (failing) { failing = false; blocked = ""; }
      else if (inFlight > 0) status.textContent = "Saving…";
      else if (status.dataset.touched) status.textContent = "Saved";
    }
    // The security token can change while the page is open (logging in again in
    // another tab gives a new one), so read the current cookie when there is one.
    function token() {
      var m = document.cookie.match(/(?:^|;\s*)csrftoken=([^;]+)/);
      return m ? decodeURIComponent(m[1]) : csrf;
    }
    function send(question, choice) {
      inFlight++;
      paintSave();
      fetch(form.dataset.saveUrl, {
        method: "POST",
        credentials: "same-origin",
        headers: { "Content-Type": "application/json", "X-CSRFToken": token() },
        body: JSON.stringify({ question: question, choice: choice }),
      })
        .then(function (r) {
          if (r.status === 409) {
            // The attempt is over on the server: hand everything in now.
            leaving = true;
            form.dataset.auto = "1";
            closeSubmitDialog();
            freshenToken(form);
            form.submit();
            return;
          }
          // 401: logged out in the middle of the quiz. 403: this page's security token is stale.
          if (r.status === 401) { blocked = "login"; throw new Error("logged out"); }
          if (r.status === 403) { blocked = "reload"; throw new Error("stale page"); }
          if (!r.ok) throw new Error("save failed");
          // Only the server's own {"ok": true} counts as saved (a login page is a 200 too).
          return r.json().then(function (data) {
            if (!data || data.ok !== true) throw new Error("save failed");
            if (pending[question] === choice) delete pending[question];
            if (!Object.keys(pending).length) { failing = false; blocked = ""; }
          });
        })
        .catch(function () { failing = true; })
        .then(function () { inFlight--; paintSave(); });
    }
    function retry() {
      if (inFlight || leaving) return;
      Object.keys(pending).forEach(function (q) { send(q, pending[q]); });
    }
    form.addEventListener("change", function (e) {
      var input = e.target;
      if (input.type !== "radio") return;
      paint();
      if (status) status.dataset.touched = "1";
      var question = input.name.slice(2);
      pending[question] = input.value;
      send(question, input.value);
    });
    window.addEventListener("online", retry);
    // Coming back from the log-in tab: try the waiting answers straight away.
    window.addEventListener("focus", function () { if (failing) retry(); });
    setInterval(function () { if (failing) retry(); }, 8000);
    window.addEventListener("beforeunload", function (e) {
      if (leaving || form.dataset.auto || !failing || !Object.keys(pending).length) return;
      e.preventDefault();
      e.returnValue = "";
    });
    // Submit confirmation in the page's own design: a native <dialog>, so focus
    // trapping, Escape and the backdrop come from the browser.
    var dialog = document.getElementById("submit-dialog");
    var useDialog = !!(dialog && dialog.showModal);
    var confirmBtn = document.getElementById("submit-confirm");
    var cancelBtn = document.getElementById("submit-cancel");
    var gotoBtn = document.getElementById("submit-goto");
    var missingBox = document.getElementById("submit-missing");
    var missingText = document.getElementById("submit-missing-text");
    var confirmed = false;
    function freshToken() {
      var field = form.querySelector("[name=csrfmiddlewaretoken]");
      if (field) field.value = token();
    }
    var afterClose = null;      // what to do once the dialog has closed

    function missingLine(missing) {
      return missing + " of " + total + " question" + (missing > 1 ? "s are" : " is") + " unanswered";
    }
    function openConfirm() {
      var missing = total - answered();
      if (missingBox) missingBox.hidden = missing <= 0;
      if (missingText && missing > 0) missingText.textContent = missingLine(missing) + ".";
      afterClose = null;
      dialog.showModal();
      // The safer button gets the focus while something is still unanswered.
      (missing > 0 ? cancelBtn : confirmBtn).focus();
    }
    if (useDialog) {
      cancelBtn.addEventListener("click", function () { dialog.close(); });
      gotoBtn.addEventListener("click", function () { afterClose = goToUnanswered; dialog.close(); });
      // A click on the backdrop lands on the dialog element itself, outside its box.
      dialog.addEventListener("click", function (e) {
        if (e.target !== dialog) return;
        var r = dialog.getBoundingClientRect();
        if (e.clientX < r.left || e.clientX > r.right || e.clientY < r.top || e.clientY > r.bottom) dialog.close();
      });
      dialog.addEventListener("close", function () {
        if (leaving) return;
        if (afterClose) { var next = afterClose; afterClose = null; next(); }
        else if (submitBtn) submitBtn.focus();
      });
      confirmBtn.addEventListener("click", function () {
        if (confirmed) return;
        confirmed = true;
        leaving = true;
        confirmBtn.disabled = true;
        cancelBtn.disabled = true;
        confirmBtn.dataset.label = confirmBtn.textContent;
        confirmBtn.textContent = confirmBtn.dataset.busyLabel || confirmBtn.textContent;
        busy(form);
        freshToken();
        form.submit();
      });
      // Back from the next page via the browser's page cache: make the form usable again.
      window.addEventListener("pageshow", function (e) {
        if (!e.persisted) return;
        confirmed = false;
        leaving = false;
        confirmBtn.disabled = false;
        cancelBtn.disabled = false;
        if (confirmBtn.dataset.label) confirmBtn.textContent = confirmBtn.dataset.label;
        if (dialog.open) dialog.close();
      });
    }
    form.addEventListener("submit", function (e) {
      // Already confirmed and on its way: a second submit must not go out.
      if (confirmed) { e.preventDefault(); return; }
      if (!form.dataset.auto) {
        if (useDialog) {
          e.preventDefault();
          if (!dialog.open) openConfirm();
          return;
        }
        // Browsers without <dialog> (before 2022): the built-in box is the only safe fallback.
        var missing = total - answered();
        var msg = missing > 0
          ? missingLine(missing) + ". Submit anyway? You can't change your answers after this."
          : "Submit your answers? You can't change them after this.";
        if (!window.confirm(msg)) { e.preventDefault(); return; }
      }
      leaving = true;
      freshToken();
      busy(form);
    });
    paint();
  }
})();
