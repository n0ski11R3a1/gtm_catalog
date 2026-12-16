(() => {
    let profile = null;
    const preferenceKey = `gtm_printer_default:${document.body.dataset.printerUser}`;
    try {
        profile = JSON.parse(localStorage.getItem(preferenceKey) || "null");
    } catch (error) {
        console.warn("Could not read the saved printer paper preference.", error);
        return;
    }
    if (!profile || !["a4", "a5", "t58", "t80", "custom"].includes(profile.paper)) return;

    let pageSize = "A5 portrait";
    let pageMargin = "12mm";
    let bodyRules = "padding: 0;";
    if (profile.paper === "a4") {
        pageSize = "A4 portrait";
        pageMargin = "0";
        bodyRules = "padding: 10mm;";
    } else if (profile.paper === "t58" || profile.paper === "t80" || profile.paper === "custom") {
        const presetWidth = profile.paper === "t58" ? 58 : profile.paper === "t80" ? 80 : 0;
        const customWidth = Number(profile.width_mm);
        const width = presetWidth || (Number.isInteger(customWidth) && customWidth >= 20 && customWidth <= 300 ? customWidth : 80);
        pageSize = `${width}mm auto`;
        pageMargin = "0";
        bodyRules = `width: ${width}mm !important; max-width: ${width}mm !important; padding: 2mm !important; font-size: 12px !important; box-sizing: border-box !important;`;
    }

    const style = document.createElement("style");
    style.textContent = `
        @page { size: ${pageSize}; margin: ${pageMargin}; }
        @media print {
            body { ${bodyRules} }
            .invoice-sheet, .settlement-print-sheet { width: 100% !important; max-width: none !important; margin: 0 !important; padding: 0 !important; border: 0 !important; }
            h1 { font-size: 15px !important; }
            th, td { padding: 1px 2px !important; }
            .invoice-meta { display: block !important; }
        }
    `;
    document.head.appendChild(style);
})();
