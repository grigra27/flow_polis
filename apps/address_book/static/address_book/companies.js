// Keep the active insurer visible when the profile reloads, without moving the page.
window.addEventListener("pageshow", () => {
    const list = document.querySelector(".firm-scroll");
    const current = list?.querySelector('[aria-current="true"]');
    if (!current) return;
    const row = current.getBoundingClientRect();
    const box = list.getBoundingClientRect();
    const other = list.querySelector(".firm-other");
    const bottom = other && getComputedStyle(other).position === "sticky"
        ? other.getBoundingClientRect().top : box.bottom;
    if (row.top < box.top || row.bottom > bottom) {
        list.scrollTop += row.top - box.top - (box.height - row.height) / 2;
    }
});
