// A reloaded blob has no tree router. A same-document Back can still
// restore a tree URL from before the reload, including its ref_type.
// Vue replaces the original header mount before deferred scripts run.
(() => {
  const root = document.currentScript.dataset.projectRoot;
  window.addEventListener('popstate', () => {
    if (location.pathname.startsWith(`${root}/-/tree/`) || location.pathname === root) {
      location.reload();
    }
  });
})();
