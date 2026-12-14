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
