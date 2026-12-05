document.querySelectorAll('[data-action="print"]').forEach(function (el) {
    el.addEventListener('click', function () { window.print(); });
});
var copyButton = document.getElementById('copy-equipment-link');
if (copyButton) copyButton.addEventListener('click', async function () {
    var status = document.getElementById('copy-link-status');
    try {
        await navigator.clipboard.writeText(copyButton.dataset.link);
        status.textContent = 'Link copied.';
    } catch (error) {
        status.textContent = 'Clipboard access is unavailable. Open the label on a secure connection to copy the link.';
    }
});
document.querySelectorAll('form[data-confirm]').forEach(function (form) {
    form.addEventListener('submit', function (event) {
        if (!window.confirm(form.getAttribute('data-confirm'))) event.preventDefault();
    });
});
