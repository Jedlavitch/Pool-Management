/* "Keep Mar A Lavitch on your phone": invites guests to save the site to their
   Home Screen. Phones only, never inside the saved app, and "Not now" keeps it
   quiet for a month. */
(function () {
  'use strict';
  const KEY = 'mal_install_later', MONTH = 30 * 864e5;
  const ua = navigator.userAgent;
  const apple = /iPhone|iPad|iPod/.test(ua) || (/Macintosh/.test(ua) && navigator.maxTouchPoints > 1);
  const android = /Android/.test(ua);
  const saved = navigator.standalone === true || matchMedia('(display-mode: standalone)').matches;
  const get = k => { try { return localStorage.getItem(k); } catch (e) { return null; } };
  const put = (k, v) => { try { localStorage.setItem(k, v); } catch (e) {} };

  // A saved app on iPhone doesn't share this page's memory, so on a pass page
  // the app is told to open that very pass.
  const code = location.pathname === '/pass' && new URLSearchParams(location.search).get('c');
  const link = document.createElement('link');
  link.rel = 'manifest';
  link.href = '/guest.webmanifest' + (code ? '?c=' + encodeURIComponent(code) : '');
  if (!/\.github\.io$/i.test(location.hostname) && location.protocol !== 'file:') document.head.append(link);

  let offer = null, box = null;
  addEventListener('beforeinstallprompt', e => { e.preventDefault(); offer = e; });
  addEventListener('appinstalled', () => { put(KEY, Date.now() + MONTH * 12); close(); });

  function close() { if (box) { box.remove(); box = null; document.body.style.paddingBottom = ''; } }

  window.offerInstall = function () {
    if (box || saved || !(apple || android) || Number(get(KEY)) > Date.now() || get('pm_worker_id')) return;
    box = document.createElement('aside');
    box.className = 'install';
    box.setAttribute('aria-label', 'Save as an app');
    box.innerHTML = `<img src="/icon-180.png" width="52" height="52" alt=""/>
      <div><b>Make Mar A Lavitch an app</b><p>Keep your pass one tap away, and turn on alerts for your orders and events.</p></div>
      <ol hidden></ol>
      <div class="acts"><button type="button" class="yes">Add to Home Screen</button><button type="button" class="no">Not now</button></div>`;
    const steps = apple
      ? ['Tap your browser\'s <b>Share</b> button. If you don\'t see it, tap the <b>three dots</b> first.', 'Choose <b>Add to Home Screen</b>.', 'Tap <b>Add</b>, then open it from your Home Screen.']
      : ['Open your browser\'s menu, the <b>three dots</b>.', 'Choose <b>Add to Home screen</b> or <b>Install app</b>.'];
    box.querySelector('.no').onclick = () => { put(KEY, Date.now() + MONTH); close(); };
    box.querySelector('.yes').onclick = async () => {
      if (offer) { const o = offer; offer = null; o.prompt(); const r = await o.userChoice; if (r && r.outcome === 'accepted') close(); return; }
      const ol = box.querySelector('ol');
      ol.innerHTML = steps.map(s => `<li>${s}</li>`).join(''); ol.hidden = false;
      box.querySelector('.yes').hidden = true; box.querySelector('.no').textContent = 'Got it';
      room();
    };
    const room = () => { document.body.style.paddingBottom = box.offsetHeight + 20 + 'px'; };
    document.body.append(box); room();
  };
})();
