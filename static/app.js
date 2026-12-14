document.querySelectorAll('[data-copy]').forEach((button) => {
  button.addEventListener('click', async () => {
    const input = document.getElementById(button.dataset.copy);
    const status = document.getElementById('copy-status');
    try {
      await navigator.clipboard.writeText(input.value);
      status.textContent = 'Join code copied.';
    } catch {
      input.focus();
      input.select();
      status.textContent = 'Join code selected. Copy it from the field.';
    }
  });
});

if (!window.matchMedia('(prefers-reduced-motion: reduce)').matches) {
  const rows = Array.from(document.querySelectorAll('.standings tr[data-move]'));
  const positions = rows.map(row => row.getBoundingClientRect().top);
  rows.forEach((row, index) => {
    const oldPosition = positions[index + Number(row.dataset.move)];
    if (oldPosition === undefined || oldPosition === positions[index]) return;
    row.animate([
      { transform: 'translateY(' + (oldPosition - positions[index]) + 'px)' },
      { transform: 'translateY(0)' }
    ], { duration: 460, delay: 560, easing: 'ease-out', fill: 'backwards' });
  });
}

const formatSelect = document.getElementById('format');
if (formatSelect) {
  function showFormatSettings() {
    const playoffs = formatSelect.value === 'playoff';
    document.getElementById('qualifier-settings').hidden = !playoffs;
    const qualifiers = document.getElementById('qualifiers');
    qualifiers.disabled = !playoffs;
    qualifiers.required = playoffs;
    qualifiers.max = document.getElementById('max_teams').value || '64';
    document.getElementById('draw-note').hidden = formatSelect.value === 'league';
  }
  formatSelect.addEventListener('change', showFormatSettings);
  document.getElementById('max_teams').addEventListener('input', showFormatSettings);
  window.addEventListener('pageshow', showFormatSettings);
  showFormatSettings();
}

const tree = document.querySelector('.cup-tree');
if (tree) {
  const columns = Array.from(tree.querySelectorAll('.cup-column'));
  const svg = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
  svg.setAttribute('class', 'cup-paths');
  svg.setAttribute('aria-hidden', 'true');
  tree.prepend(svg);
  const motion = !window.matchMedia('(prefers-reduced-motion: reduce)').matches;
  const replay = document.getElementById('replay-draw');
  let animateDraw = motion;
  if (replay && motion) {
    replay.hidden = false;
    replay.addEventListener('click', () => {
      animateDraw = true;
      drawPaths();
    });
  }

  function drawPaths() {
    const bounds = tree.getBoundingClientRect();
    const lines = [];
    columns.slice(0, -1).forEach((column, round) => {
      const next = columns[round + 1];
      const destinations = Array.from(next.querySelectorAll('[data-team]'));
      const slots = next.querySelectorAll('.cup-tie span');
      column.querySelectorAll('.cup-tie').forEach((tie, index) => {
        const winner = tie.querySelector('.through');
        const target = winner && destinations.find(el => el.dataset.team === winner.dataset.team);
        // A future odd round gets its random bye only when all results are in.
        const end = target || slots[index];
        if (!end) return;
        const from = tie.getBoundingClientRect();
        const to = end.getBoundingClientRect();
        const x = from.right - bounds.left;
        const y = from.top + from.height / 2 - bounds.top;
        const right = to.left - bounds.left;
        const bottom = to.top + to.height / 2 - bounds.top;
        const mid = (x + right) / 2;
        const path = document.createElementNS(svg.namespaceURI, 'path');
        path.setAttribute('d', 'M '+x+' '+y+' C '+mid+' '+y+' '+mid+' '+bottom+' '+right+' '+bottom);
        path.setAttribute('fill', 'none');
        path.setAttribute('stroke', target ? '#0f5b3a' : '#b5c8bb');
        path.setAttribute('stroke-width', '2');
        if (!target) path.setAttribute('stroke-dasharray', '4 5');
        if (animateDraw && winner && tie.classList.contains('just-played')) {
          winner.animate([{ opacity: .45 }, { opacity: 1 }], { duration: 380, easing: 'ease-out' });
        }
        if (animateDraw && target && tie.classList.contains('just-played')) {
          path.setAttribute('pathLength', '1');
          path.setAttribute('stroke-dasharray', '1');
          path.animate([{ strokeDashoffset: 1 }, { strokeDashoffset: 0 }],
            { duration: 620, easing: 'cubic-bezier(.22,.68,.22,1)' });
          target.animate([{ transform: 'translateX(-12px)', opacity: .3 }, { transform: 'translateX(0)', opacity: 1 }],
            { duration: 450, delay: 360, fill: 'backwards', easing: 'ease-out' });
        }
        lines.push(path);
      });
    });
    svg.replaceChildren(...lines);
    animateDraw = false;
  }

  const current = columns[Number(tree.dataset.current) - 1];
  const latest = tree.querySelector('.just-played');
  const focusColumn = latest ? latest.closest('.cup-column') : current;
  tree.parentElement.scrollLeft = Math.max(0, focusColumn.offsetLeft - 16);
  if (latest) {
    tree.parentElement.scrollTop = Math.max(0, latest.offsetTop - tree.parentElement.clientHeight / 2);
  }
  if ('ResizeObserver' in window) {
    const observer = new ResizeObserver(drawPaths);
    columns.forEach(column => observer.observe(column));
  } else {
    window.addEventListener('resize', drawPaths);
    drawPaths();
  }
}
