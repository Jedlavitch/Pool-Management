/* One sheet for "how much is there": full bottles, plus how full the open one is.
   askAmount({name, unit, qty}) gives back the new amount, or null if cancelled. */
'use strict';
(() => {
  const round = v => +(+v).toFixed(2);
  document.head.insertAdjacentHTML('beforeend', `<style>
#amt{border:0;border-radius:18px;padding:22px;width:min(420px,92vw);margin:auto;background:#fff;color:var(--ink);font-size:17px}
#amt::backdrop{background:rgba(51,32,46,.55)}
#amt h2{font-size:1.25rem;font-weight:700;margin:0 0 4px;overflow-wrap:anywhere}
#amt .amt-now{color:var(--quiet);margin:0 0 18px;font-variant-numeric:tabular-nums}
#amt .amt-line{display:flex;align-items:center;justify-content:space-between;gap:12px;font-weight:600}
#amt .amt-step{display:flex;align-items:center;gap:8px}
#amt .amt-step button{width:48px;height:48px;min-height:48px;padding:0;border:1px solid var(--field);border-radius:50%;background:#fff;color:var(--ink);font:inherit;font-size:1.4rem;line-height:1;cursor:pointer}
#amt .amt-step input{width:84px;min-height:48px;padding:0 6px;border:1px solid var(--field);border-radius:10px;background:#fff;color:var(--ink);text-align:center;font:inherit;font-weight:600;font-size:1.15rem}
#amt .amt-open{display:flex;gap:18px;align-items:center;margin-top:20px;padding-top:18px;border-top:1px solid var(--edge)}
#amt .amt-open svg{flex:none;width:64px;height:132px}#amt .amt-open>div{flex:1;min-width:0}
#amt .amt-open b{display:block;font-weight:600}#amt .amt-open span{color:var(--quiet)}
#amt input[type=range]{width:100%;height:44px;min-height:44px;margin:4px 0 0;padding:0;border:0;background:none;accent-color:var(--orange)}
#amt .amt-do{display:grid;grid-template-columns:1fr 1fr;gap:10px;margin-top:22px}
#amt .amt-do button{min-height:50px;border-radius:12px;border:1px solid var(--field);background:#fff;color:var(--ink);font:inherit;font-weight:600;cursor:pointer}
#amt .amt-do .go{background:var(--purple-deep);border-color:var(--purple-deep);color:#fff}
#amt :focus-visible{outline:3px solid var(--orange);outline-offset:2px}
</style>`);
  document.body.insertAdjacentHTML('beforeend', `<dialog id="amt" aria-labelledby="amt-t"><form method="dialog">
    <h2 id="amt-t"></h2><p class="amt-now" aria-live="polite"></p>
    <div class="amt-line"><label for="amt-n"></label><div class="amt-step"><button type="button" data-by="-1" aria-label="One less">−</button><input id="amt-n" type="number" min="0" inputmode="decimal"/><button type="button" data-by="1" aria-label="One more">+</button></div></div>
    <div class="amt-open"><svg viewBox="0 0 64 132" aria-hidden="true"><defs><clipPath id="amt-c"><path d="M8 126V58q0-12 14-19V6h20v33q14 7 14 19v68Z"/></clipPath></defs><rect class="amt-fill" x="0" width="64" y="126" height="0" fill="var(--orange)" clip-path="url(#amt-c)"/><path d="M8 126V58q0-12 14-19V6h20v33q14 7 14 19v68Z" fill="none" stroke="var(--purple-deep)" stroke-width="4" stroke-linejoin="round"/></svg>
      <div><label for="amt-r"><b>Open bottle</b><span class="amt-say"></span></label><input id="amt-r" type="range" min="0" max="9" step="1"/></div></div>
    <div class="amt-do"><button type="button" class="no">Cancel</button><button type="submit" class="go">Save</button></div></form></dialog>`);
  const box = document.getElementById('amt'), q = s => box.querySelector(s), n = q('#amt-n'), r = q('#amt-r');
  let bottles = true, unit = '';
  const total = () => round(Math.max(0, Number(n.value) || 0) + (bottles ? r.value / 10 : 0));
  function paint() {
    const t = total(), l = Number(r.value);
    q('.amt-now').textContent = `${t} ${unit}${/^(bottle|can|carton)$/.test(unit) && t !== 1 ? 's' : ''} in stock`;
    q('.amt-say').textContent = l ? `About ${l * 10}% full` : 'None open';
    r.setAttribute('aria-valuetext', q('.amt-say').textContent);
    q('.amt-fill').setAttribute('height', l * 8.8); q('.amt-fill').setAttribute('y', 126 - l * 8.8);
  }
  box.oninput = paint;
  box.onclick = e => { const by = Number(e.target.dataset.by); if (by) { n.value = round(Math.max(0, (Number(n.value) || 0) + by)); paint(); } };
  window.askAmount = item => new Promise(done => {
    unit = item.unit || 'bottle'; bottles = /^bottles?$/i.test(unit);
    // Tenths are as fine as anybody can judge, so 1.97 is two full ones.
    const qty = Math.max(0, Number(item.qty) || 0), tenths = Math.round(qty * 10);
    q('h2').textContent = item.name; q('.amt-line label').textContent = bottles ? 'Full bottles' : `How many ${unit}`;
    q('.amt-open').hidden = !bottles; q('.amt-open').style.display = bottles ? '' : 'none';
    n.step = bottles ? 1 : 'any'; n.value = bottles ? Math.floor(tenths / 10) : round(qty); r.value = bottles ? tenths % 10 : 0;
    paint();
    let out = null;
    q('form').onsubmit = e => { if (n.value === '') { e.preventDefault(); n.focus(); return; } out = total(); };
    q('.no').onclick = () => box.close();
    box.onclose = () => done(out);
    box.showModal(); q('.amt-do .go').focus({ preventScroll: true });
  });
})();
