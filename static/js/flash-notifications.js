(() => {
    document.querySelectorAll(".app-notice[data-auto-dismiss='true']").forEach((notice) => {
        const timeout = window.setTimeout(() => {
            if (window.bootstrap?.Alert) {
                window.bootstrap.Alert.getOrCreateInstance(notice).close();
            } else {
                notice.remove();
            }
        }, 4500);

        notice.addEventListener("close.bs.alert", () => window.clearTimeout(timeout), { once: true });
    });
})();
