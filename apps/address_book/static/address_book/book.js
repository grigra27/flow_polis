(() => {
    const root = document.querySelector(".book");
    root.addEventListener("click", async event => {
        const copy = event.target.closest("[data-copy]");
        if (copy) {
            const feedback = root.querySelector("#copied");
            try {
                await navigator.clipboard.writeText(copy.dataset.copy);
                feedback.textContent = "Скопировано";
            } catch {
                feedback.textContent = "Выделите текст и скопируйте вручную";
            }
        } else if (!event.target.closest("a,button,input") && !window.getSelection().toString()) {
            event.target.closest("tr")?.querySelector(".book-pick")?.click();
        }
    });
    const missing = image => {
        const icon = document.createElement("span");
        icon.className = "bi bi-building me-2 bg-light rounded d-inline-grid align-items-center text-center";
        icon.style.width = image.style.width;
        icon.style.height = image.style.height;
        image.replaceWith(icon);
    };
    root.querySelectorAll("img.insurer-logo,img.branch-logo").forEach(image => {
        if (image.complete && !image.naturalWidth) missing(image);
        else image.addEventListener("error", () => missing(image), {once:true});
    });
})();

(() => {
    const form = document.getElementById("transfer-review");
    const all = form?.querySelector("[data-all]");
    if (!all) return;
    const rows = Array.from(form.elements).filter(el => el.name === "rows");
    const refresh = () => {
        const count = rows.filter(el => el.checked).length;
        all.checked = count === rows.length;
        all.indeterminate = count > 0 && !all.checked;
        form.querySelector("[data-count]").textContent = `(${count} из ${rows.length})`;
        form.querySelectorAll("button").forEach(button => button.disabled = count === 0);
    };
    all.addEventListener("change", () => {
        rows.forEach(el => el.checked = all.checked);
        refresh();
    });
    rows.forEach(el => el.addEventListener("change", refresh));
    window.addEventListener("pageshow", refresh);
    refresh();
})();
