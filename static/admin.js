// Switching layout reloads the page: ask first if the form below has unsaved edits.
(function () {
  var main = document.querySelector('form[action$="/admin/save"]');
  var lf = document.getElementById('layout-form');
  if (!main || !lf) return;
  var dirty = false;
  main.addEventListener('input', function () { dirty = true; });
  lf.addEventListener('submit', function (e) {
    if (dirty && !confirm(lf.dataset.confirm)) e.preventDefault();
  });
})();

// The CSP forbids inline handlers: anything with data-confirm asks first (buttons on click, forms on submit).
document.addEventListener('click', function (e) {
  var b = e.target.closest && e.target.closest('button[data-confirm]');
  if (b && !confirm(b.dataset.confirm)) e.preventDefault();
});
document.addEventListener('submit', function (e) {
  var f = e.target;
  if (f.matches && f.matches('form[data-confirm]:not(#layout-form)') && !confirm(f.dataset.confirm)) e.preventDefault();
});
