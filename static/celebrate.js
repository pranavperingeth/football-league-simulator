(function(){
  var reduce = window.matchMedia && matchMedia('(prefers-reduced-motion: reduce)').matches;
  window.launchConfetti = function(){
    if (reduce) return;
    var c = document.createElement('canvas');
    c.style.cssText = 'position:fixed;inset:0;width:100%;height:100%;pointer-events:none;z-index:9999';
    document.body.appendChild(c);
    c.width = innerWidth; c.height = innerHeight;
    var ctx = c.getContext('2d');
    var colors = ['#f5c542','#2ecc71','#4c8dff','#e5534b','#ffffff'];
    var ps = [];
    for (var i = 0; i < 170; i++) ps.push({
      x: Math.random() * c.width, y: -20 - Math.random() * c.height * 0.5,
      w: 6 + Math.random() * 6, h: 8 + Math.random() * 8,
      vx: -2 + Math.random() * 4, vy: 2 + Math.random() * 4,
      r: Math.random() * 6, vr: -0.2 + Math.random() * 0.4, c: colors[i % colors.length]});
    var t0 = performance.now();
    (function frame(t){
      ctx.clearRect(0, 0, c.width, c.height);
      ps.forEach(function(p){
        p.x += p.vx; p.y += p.vy; p.vy += 0.04; p.r += p.vr;
        ctx.save(); ctx.translate(p.x, p.y); ctx.rotate(p.r);
        ctx.fillStyle = p.c; ctx.fillRect(-p.w / 2, -p.h / 2, p.w, p.h); ctx.restore();
      });
      if (t - t0 < 4500) requestAnimationFrame(frame); else c.remove();
    })(t0);
  };
  var flag = document.querySelector('[data-party]');
  if (flag) {
    var key = 'party-' + flag.getAttribute('data-party');
    var force = location.search.indexOf('party=1') !== -1;
    var seen = false;
    try { seen = sessionStorage.getItem(key); } catch (e) {}
    if (force || !seen) {
      try { sessionStorage.setItem(key, '1'); } catch (e) {}
      setTimeout(launchConfetti, 300);
    }
  }
})();
