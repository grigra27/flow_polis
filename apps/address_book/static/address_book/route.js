(() => {
    const filter = document.getElementById("route-filter");
    if (!filter) return;
    const changed = document.getElementById("route-changed");
    const panels = ["route-result", "route-editor"].map(id => document.getElementById(id));
    const direction = filter.elements.namedItem("direction");
    const insurer = filter.elements.namedItem("insurer");
    function refresh() {
        if (direction) {
            const split = !!insurer.selectedOptions[0]?.dataset.split;
            direction.closest("label").hidden = !split;
            direction.disabled = !split;
            direction.required = split;
            if (!split) direction.value = "";
        }
        const dirty = Array.from(filter.querySelectorAll("select")).some(select => {
            const initial = Array.from(select.options).findIndex(option => option.defaultSelected);
            return select.selectedIndex !== Math.max(0, initial);
        });
        changed.hidden = !dirty;
        panels.forEach(panel => { if (panel) panel.hidden = dirty; });
    }
    filter.addEventListener("input", refresh);
    filter.addEventListener("change", refresh);
    window.addEventListener("pageshow", refresh);
    refresh();
})();
