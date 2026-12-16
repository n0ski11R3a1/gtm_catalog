document.querySelectorAll("[data-expense-denominations]").forEach((details) => {
    const form = details.closest("form");
    const method = form.querySelector('[name="payment_method"]');
    const amount = form.querySelector('[name="amount"]');
    const warning = details.querySelector("[data-expense-denomination-warning]");

    const update = () => {
        const isCash = method.value === "cash";
        details.hidden = !isCash;
        const total = Array.from(details.querySelectorAll("[data-denomination]"))
            .reduce((sum, input) => (
                sum + (Number(input.value) || 0) * Number(input.dataset.denomination)
            ), 0);
        warning.hidden = (
            !isCash
            || total === 0
            || Math.abs(total - (Number(amount.value) || 0)) <= 0.5
        );
    };

    form.addEventListener("input", update);
    method.addEventListener("change", update);
    update();
});
