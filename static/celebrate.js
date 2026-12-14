(() => {
  const reduced = matchMedia('(prefers-reduced-motion: reduce)');
  const board = document.querySelector('.board');
  const champion = document.querySelector('[data-party]');
  const stickers = document.querySelectorAll('.award, .league-card');
  let currentShow;

  function stopShow() {
    currentShow?.remove();
    currentShow = null;
  }

  function celebrate(target, title, trophy) {
    if (reduced.matches || !target) return;
    stopShow();
    const show = document.createElement('div');
    currentShow = show;
    show.className = 'celebration';
    show.setAttribute('aria-hidden', 'true');
    const banner = document.createElement('span');
    banner.className = 'roar';
    banner.textContent = title;
    show.append(banner);

    // Two cannons fire in opposite arcs. Keep the particles inside the stage.
    const count = target.clientWidth < 500 ? 16 : 32;
    const palette = ['#c4f4d7', '#93bcff', '#fff', '#a79afd'];
    for (let i = 0; i < count; i++) {
      const piece = document.createElement('i');
      const direction = i % 2 ? -1 : 1;
      piece.style.left = direction === 1 ? '8%' : '92%';
      piece.style.setProperty('--travel', direction * (8 + Math.random() * 60) + 'cqw');
      piece.style.setProperty('--height', -(48 + Math.random() * 60) + 'cqh');
      piece.style.setProperty('--turn', direction * (130 + Math.random() * 400) + 'deg');
      piece.style.animationDelay = (Math.random() * 180 + 160) + 'ms';
      if (i % 4 < 2) {
        piece.className = 'flying-sticker';
        piece.textContent = i % 8 < 2 ? (trophy ? '🏆' : '⚽') : '★';
      } else {
        piece.style.background = palette[Math.floor(i / 2) % palette.length];
      }
      show.append(piece);
    }
    target.append(show);
    window.setTimeout(() => {
      if (show === currentShow) stopShow();
    }, 1800);
  }

  function replayScore() {
    const goals = Number(board.querySelector('.scoreline')?.dataset.goals);
    const title = goals === 0 ? 'CLEAN SHEETS!' : goals >= 6 ? 'GOAL FEST!' : 'GOOOAL!';
    celebrate(board, title, false);
  }

  function configureReplay() {
    document.querySelectorAll('.replay').forEach(button => {
      button.hidden = reduced.matches;
    });
    if (reduced.matches) {
      stopShow();
      stickers.forEach(card => card.classList.remove('dealt'));
    }
  }

  configureReplay();
  reduced.addEventListener('change', configureReplay);
  board?.querySelector('.replay')?.addEventListener('click', replayScore);
  if (board?.matches('.updated') && board.querySelector('.replay')) replayScore();

  if (champion) {
    const party = () => celebrate(champion, 'CHAMPIONS!', true);
    champion.querySelector('.replay').addEventListener('click', party);
    const key = 'party-' + champion.dataset.party;
    try {
      if (new URLSearchParams(location.search).has('party') || !sessionStorage.getItem(key)) party();
      sessionStorage.setItem(key, '1');
    } catch {
      party();
    }
  }

  if (stickers.length && !reduced.matches && 'IntersectionObserver' in window) {
    const observer = new IntersectionObserver(entries => {
      entries.forEach(({target, isIntersecting}, index) => {
        if (!isIntersecting) return;
        target.style.setProperty('--deal-delay', Math.min(index, 4) * 65 + 'ms');
        target.classList.add('dealt');
        observer.unobserve(target);
      });
    });
    stickers.forEach(card => observer.observe(card));
  }
})();
