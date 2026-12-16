(() => {
    const searchInput = document.getElementById("repSearch");
    const count = document.getElementById("repCount");
    const tableBody = document.getElementById("repTableBody");
    if (!searchInput || !count || !tableBody) return;

    const rows = Array.from(tableBody.querySelectorAll(".rep-table-row"));
    const emptyRow = document.getElementById("repSearchEmpty");
    let activeSort = "";
    let sortAscending = true;

    const updateRows = () => {
        const query = searchInput.value.trim().toLocaleLowerCase();
        let visibleCount = 0;
        rows.forEach((row) => {
            const searchable = [
                row.dataset.code,
                row.dataset.name,
                row.dataset.team,
                row.dataset.status,
                row.dataset.mobileUsername,
            ].join(" ").toLocaleLowerCase();
            row.hidden = !searchable.includes(query);
            if (!row.hidden) visibleCount += 1;
        });
        if (emptyRow) emptyRow.hidden = visibleCount > 0;
        count.textContent = query
            ? `${visibleCount} of ${rows.length} reps`
            : `${rows.length} ${rows.length === 1 ? "rep" : "reps"}`;
    };

    searchInput.addEventListener("input", updateRows);
    tableBody.querySelectorAll(".rep-sort-button").forEach((button) => {
        button.addEventListener("click", () => {
            const key = button.dataset.sortKey;
            sortAscending = activeSort === key ? !sortAscending : true;
            activeSort = key;
            const direction = sortAscending ? 1 : -1;
            rows.sort((left, right) => (
                (left.dataset[key] || "").localeCompare(
                    right.dataset[key] || "",
                    undefined,
                    { numeric: true, sensitivity: "base" },
                ) * direction
            ));
            rows.forEach((row) => tableBody.insertBefore(row, emptyRow));
            tableBody.querySelectorAll(".rep-sort-button").forEach((candidate) => {
                const header = candidate.closest("th");
                const active = candidate === button;
                header.setAttribute(
                    "aria-sort",
                    active ? (sortAscending ? "ascending" : "descending") : "none",
                );
                candidate.querySelector("i").className = active
                    ? `bi ${sortAscending ? "bi-sort-up" : "bi-sort-down"}`
                    : "bi bi-arrow-down-up";
            });
        });
    });
})();
