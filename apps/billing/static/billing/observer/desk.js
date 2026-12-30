(() => {
    const bar = document.querySelector(".bd-desk .bd-months");
    if (!bar) return;
    const desk = bar.closest(".bd-desk");
    const track = bar.querySelector(".bd-track");
    const selected = track.querySelector("[aria-current]");
    const menu = document.querySelector(".app-navbar-sticky");

    const submenu = document.getElementById("ecosystemStrip");
    function measure() {
        const top = Math.ceil((menu?.getBoundingClientRect().height || 0) + (submenu?.getBoundingClientRect().height || 0));
        desk.style.setProperty("--bd-nav", top + "px");
        desk.style.setProperty("--bd-strip", bar.offsetHeight + "px");
        // Move only the horizontal strip. Do not disturb a restored scroll position.
        if (selected && track.scrollWidth > track.clientWidth) {
            const item = selected.getBoundingClientRect();
            const box = track.getBoundingClientRect();
            if (item.left < box.left || item.right > box.right) {
                track.scrollLeft += item.left - box.left + (item.width - box.width) / 2;
            }
        }
    }

    // A Shift+Tab can focus a control still inside the viewport but under the bar.
    desk.addEventListener("focusin", ({target}) => {
        if (!target.closest(".bd-board") || !target.matches(":focus-visible")) return;
        requestAnimationFrame(() => {
            if (document.activeElement !== target) return;
            const gap = target.getBoundingClientRect().top - bar.getBoundingClientRect().bottom;
            if (gap < 0) window.scrollBy(0, gap - 8);
        });
    });

    measure();
    if (window.ResizeObserver) {
        const observer = new ResizeObserver(measure);
        if (menu) observer.observe(menu);
        if (submenu) observer.observe(submenu);
        observer.observe(bar);
    } else {
        window.addEventListener("resize", measure);
    }
})();
