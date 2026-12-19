(function () {
  'use strict';
  window.__EASYCORE_DESKTOP_CONSOLE__ = true;

  function rewriteLinks() {
    try {
      document.querySelectorAll('a[href="/"], a[href="/easycore/"]').forEach(function (a) {
        a.setAttribute('href', '/console');
      });
    } catch (e) { /* 忽略 */ }
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', rewriteLinks);
  } else {
    rewriteLinks();
  }
  window.addEventListener('load', rewriteLinks);
})();
