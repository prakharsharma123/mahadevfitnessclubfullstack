// Theme toggle (persists in localStorage, applied pre-paint in an inline
// script in <head> too, so there's no light-mode flash on reload)
document.addEventListener('DOMContentLoaded', function () {
  var toggle = document.getElementById('themeToggle');
  if (toggle) {
    toggle.addEventListener('click', function () {
      var current = document.documentElement.getAttribute('data-theme') || 'light';
      var next = current === 'light' ? 'dark' : 'light';
      document.documentElement.setAttribute('data-theme', next);
      localStorage.setItem('theme', next);
    });
  }

  // Mobile nav burger
  var navToggle = document.getElementById('navToggle');
  var navLinks = document.getElementById('navLinks');
  if (navToggle && navLinks) {
    navToggle.addEventListener('click', function () {
      navLinks.classList.toggle('open');
    });
  }
});


// Auto logout after 7 minutes without activity (server enforces it too).
// Runs only while logged in (the server sets the gym_auth cookie).
(function () {
  var LIMIT = 7 * 60 * 1000, PING_EVERY = 60 * 1000, KEY = 'gym_last_activity';
  if (document.cookie.indexOf('gym_auth=1') === -1) return;
  var lastPing = 0, dirty = false;
  function now() { return Date.now(); }
  function store(t) { try { localStorage.setItem(KEY, String(t)); } catch (e) {} }
  function read() { try { return parseInt(localStorage.getItem(KEY), 10) || 0; } catch (e) { return 0; } }
  var local = now(); store(local);
  function activity() {
    local = now(); store(local); dirty = true;
    if (local - lastPing > PING_EVERY) ping();
  }
  function ping() {
    lastPing = now(); dirty = false;
    fetch('/session/ping', { method: 'POST', cache: 'no-store', credentials: 'same-origin' })
      .then(function (r) { if (r.status === 401) expire(); }).catch(function () {});
  }
  function expire() { window.location.href = '/session-expired'; }
  ['mousemove', 'mousedown', 'keydown', 'scroll', 'touchstart', 'click'].forEach(function (ev) {
    window.addEventListener(ev, activity, { passive: true });
  });
  setInterval(function () {
    var last = Math.max(local, read());   // other tabs count as activity too
    if (now() - last > LIMIT) expire();
    else if (dirty && now() - lastPing > PING_EVERY) ping();
  }, 10000);
})();
