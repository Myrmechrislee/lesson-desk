(() => {
  'use strict';
  const mobile = window.lessonDeskMobile = window.matchMedia('(max-width: 767px), (max-height: 500px) and (pointer: coarse)');
  const menu = document.querySelector('[data-mobile-menu]'), open = document.querySelector('[data-mobile-menu-open]');
  if (menu && open) {
    open.addEventListener('click', () => { menu.showModal(); open.setAttribute('aria-expanded', 'true'); });
    menu.querySelector('[data-mobile-menu-close]').addEventListener('click', () => menu.close());
    menu.addEventListener('close', () => open.setAttribute('aria-expanded', 'false'));
    mobile.addEventListener('change', () => { if (!mobile.matches && menu.open) menu.close(); });
  }
  // A direct whiteboard URL on a phone shows the desktop notice without
  // starting the canvas, polling, or camera preview. Reload when switching size.
  if (document.querySelector('[data-whiteboard]')) mobile.addEventListener('change', () => window.location.reload());
})();
