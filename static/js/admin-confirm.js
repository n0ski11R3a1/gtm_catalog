(() => {
    const modalElement = document.getElementById("adminConfirmModal");
    const messageElement = document.getElementById("adminConfirmMessage");
    const confirmButton = document.getElementById("adminConfirmSubmit");
    if (!modalElement || !messageElement || !confirmButton || !window.bootstrap) {
        document.addEventListener("submit", (event) => {
            const form = event.target;
            const submitter = event.submitter;
            const message = form instanceof HTMLFormElement
                ? (form.dataset.confirmMessage || submitter?.dataset.confirmMessage)
                : "";
            if (
                form instanceof HTMLFormElement
                && message
                && !window.confirm(message)
            ) {
                event.preventDefault();
            }
        });
        return;
    }

    const modal = window.bootstrap.Modal.getOrCreateInstance(modalElement);
    let pendingForm = null;
    let pendingSubmitter = null;

    document.addEventListener("submit", (event) => {
        const form = event.target;
        if (!(form instanceof HTMLFormElement)) return;
        if (form.dataset.confirmApproved === "true") {
            delete form.dataset.confirmApproved;
            return;
        }
        const message = form.dataset.confirmMessage || event.submitter?.dataset.confirmMessage;
        if (!message) return;

        event.preventDefault();
        pendingForm = form;
        pendingSubmitter = event.submitter;
        messageElement.textContent = message;
        modal.show();
    });

    confirmButton.addEventListener("click", () => {
        if (!pendingForm) return;
        const form = pendingForm;
        const submitter = pendingSubmitter;
        pendingForm = null;
        pendingSubmitter = null;
        form.dataset.confirmApproved = "true";
        modal.hide();
        form.requestSubmit(submitter || undefined);
        queueMicrotask(() => delete form.dataset.confirmApproved);
    });

    modalElement.addEventListener("hidden.bs.modal", () => {
        pendingForm = null;
        pendingSubmitter = null;
    });
})();
