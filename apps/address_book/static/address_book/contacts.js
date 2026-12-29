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

(() => {
    const form = document.querySelector(".contacts-search");
    const query = form?.querySelector('input[name="q"]');
    const count = form?.querySelector(".contacts-matches");
    if (count) query.addEventListener("input", () => {
        count.hidden = query.value !== query.defaultValue;
    });
    form?.addEventListener("change", event => {
        if (event.target.matches("select")) form.requestSubmit();
    });
    const list = document.querySelector(".contacts-scroll");
    if (!list) return;
    const feedback = document.querySelector(".contacts-feedback");
    let timeout;
    let expanded;
    function closeChoices() {
        if (!expanded) return;
        document.getElementById(expanded.getAttribute("aria-controls")).hidden = true;
        expanded.setAttribute("aria-expanded", "false");
        expanded = null;
    }
    document.addEventListener("click", event => {
        if (expanded && !expanded.closest(".contact-entry").contains(event.target)) closeChoices();
    });
    list.addEventListener("keydown", event => {
        if (event.key === "Escape" && expanded) {
            expanded.focus();
            closeChoices();
        }
    });
    list.addEventListener("click", async event => {
        const toggle = event.target.closest("[data-address-toggle]");
        if (toggle) {
            const opening = expanded !== toggle;
            closeChoices();
            if (!opening) return;
            expanded = toggle;
            toggle.setAttribute("aria-expanded", "true");
            const choices = document.getElementById(toggle.getAttribute("aria-controls"));
            choices.hidden = false;
            choices.querySelector("button").focus({preventScroll:true});
            choices.scrollIntoView({block:"nearest"});
            return;
        }
        const copy = event.target.closest("[data-row-copy]");
        if (!copy) return;
        try {
            await navigator.clipboard.writeText(copy.dataset.rowCopy);
            feedback.textContent = "Скопировано";
            if (expanded?.closest(".contact-entry") === copy.closest(".contact-entry")) {
                expanded.focus();
                closeChoices();
            }
        } catch {
            feedback.textContent = "Откройте карточку и скопируйте адрес вручную";
        }
        clearTimeout(timeout);
        timeout = setTimeout(() => { feedback.textContent = ""; }, 3000);
    });
})();
