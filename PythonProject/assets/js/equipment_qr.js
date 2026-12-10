document.querySelectorAll('[data-action="print"]').forEach(function (el) {
    el.addEventListener('click', function () { window.print(); });
});
var copyButton = document.getElementById('copy-equipment-link');
if (copyButton) copyButton.addEventListener('click', async function () {
    var status = document.getElementById('copy-link-status');
    try {
        await navigator.clipboard.writeText(copyButton.dataset.link);
        status.textContent = 'Copied!';
    } catch (error) {
        var linkInput = document.querySelector('.link-preview');
        if (linkInput) {
            linkInput.select();
            linkInput.setSelectionRange(0, linkInput.value.length);
        }
        status.textContent = document.execCommand('copy')
            ? 'Copied!'
            : 'Clipboard access is unavailable. Select and copy the link.';
    }
});
document.querySelectorAll('form[data-confirm]').forEach(function (form) {
    form.addEventListener('submit', function (event) {
        if (!window.confirm(form.getAttribute('data-confirm'))) event.preventDefault();
    });
});
