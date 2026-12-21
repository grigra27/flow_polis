(() => {
    const list = document.querySelector(".contacts-scroll");
    const current = list?.querySelector('[aria-current="true"]');
    if (!current) return;

    // Keep only scroll offsets and list positions, never contact data or search terms.
    const desktop = matchMedia("(min-width: 851px)");
    const links = [...list.querySelectorAll(".contacts-row")];
    const key = "flow.contactPosition";
    const anchors = () => links.forEach(link => link.hash = desktop.matches ? "" : "profile");
    anchors();
    desktop.addEventListener("change", anchors);

    list.addEventListener("click", event => {
        const link = event.target.closest(".contacts-row");
        if (!link || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
        const position = {page: list.dataset.page, row: links.indexOf(link), top: list.scrollTop};
        try {
            sessionStorage.setItem(key, JSON.stringify(position));
        } catch { /* Selection is still brought into view below. */ }
    });

    window.addEventListener("pageshow", () => {
        try {
            const position = JSON.parse(sessionStorage.getItem(key));
            sessionStorage.removeItem(key);
            if (position?.page === list.dataset.page && position.row === links.indexOf(current)) {
                list.scrollTop = position.top;
            }
        } catch { /* Browser storage may be disabled. */ }
        const box = list.getBoundingClientRect();
        const row = current.getBoundingClientRect();
        if (row.top < box.top || row.bottom > box.bottom) {
            list.scrollTop += row.top - box.top - (box.height - row.height) / 2;
        }
    });
})();
