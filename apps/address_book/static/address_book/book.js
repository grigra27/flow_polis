(() => {
    const root = document.querySelector(".book");
    const menu = root.querySelector(".profile-menu");
    if (menu) {
        document.addEventListener("click", event => {
            if (menu.open && !menu.contains(event.target)) menu.open = false;
        });
        menu.addEventListener("keydown", event => {
            if (menu.open && event.key === "Escape") {
                menu.open = false;
                menu.querySelector("summary").focus();
            }
        });
    }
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
