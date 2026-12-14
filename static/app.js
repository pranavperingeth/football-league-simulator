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
