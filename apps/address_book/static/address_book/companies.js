// Desktop and compact mode share the same links, filters and counts.
(() => {
    const firms = document.querySelector("#firms");
    if (!firms) return;
    const picker = firms.querySelector(".firm-picker");
    const find = firms.querySelector(".firm-find");
    const input = firms.querySelector("#firm-filter");
    const list = firms.querySelector(".firm-scroll");
    const links = [...list.querySelectorAll("[data-organization]")];
    const empty = list.querySelector(".firm-empty");
    picker.hidden = find.hidden = false;
    const narrow = matchMedia("(max-width:1100px)");
    const anchors = () => list.querySelectorAll(".firm").forEach(link => {
        link.hash = narrow.matches ? "contacts-list" : "";
    });
    anchors();
    narrow.addEventListener("change", anchors);
    const showCurrent = () => {
        const current = list.querySelector('[aria-current="true"]');
        if (!current || !list.clientHeight || current.hidden) return;
        const box = list.getBoundingClientRect();
        const row = current.getBoundingClientRect();
        const top = list.querySelector(".firm-all").getBoundingClientRect().bottom;
        if (row.top < top || row.bottom > box.bottom) {
            list.scrollTop += row.top - top - (box.bottom - top - row.height) / 2;
        }
    };
    const normalize = text => text.toLowerCase().replace(/ё/g, "е").trim();
    const filter = () => {
        const terms = normalize(input.value).split(/\s+/);
        for (const link of links) {
            const name = normalize(link.dataset.organization);
            link.hidden = !terms.every(term => name.includes(term));
        }
        empty.hidden = links.some(link => !link.hidden);
        list.scrollTop = 0;
    };
    function showFilter(open) {
        find.setAttribute("aria-expanded", String(open));
        input.hidden = !open;
        if (open) {
            input.focus();
        } else {
            input.value = "";
            filter();
            showCurrent();
            find.focus();
        }
    }
    find.addEventListener("click", () => showFilter(input.hidden));
    input.addEventListener("input", filter);
    picker.addEventListener("click", () => {
        const open = picker.getAttribute("aria-expanded") !== "true";
        picker.setAttribute("aria-expanded", String(open));
        if (open) showCurrent();
    });
    firms.addEventListener("keydown", event => {
        if (event.key !== "Escape") return;
        if (!input.hidden) showFilter(false);
        else if (picker.offsetWidth) {
            picker.setAttribute("aria-expanded", "false");
            picker.focus();
        }
    });
    window.addEventListener("pageshow", showCurrent);
})();
