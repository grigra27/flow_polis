(() => {
    const form = document.getElementById("route-save");
    const preview = document.getElementById("route-preview");
    if (!form || !preview) return;

    const cards = Array.from(form.querySelectorAll(".route-person"));
    const original = document.getElementById("route-original");
    const save = form.querySelector('button[value="active"]');
    const forward = form.dataset.purpose === "forward";
    const status = document.getElementById("route-progress");

    const selected = document.getElementById("route-selected");
    const candidates = document.getElementById("route-candidates");
    const available = document.getElementById("route-available");
    const add = document.getElementById("route-add");
    const search = document.getElementById("route-search");
    const empty = document.getElementById("route-empty");
    const enable = form.querySelector('button[value="enable"]');

    function filter() {
        const term = search.value.trim().toLocaleLowerCase();
        for (const card of available.children) {
            const name = card.firstElementChild.textContent.toLocaleLowerCase();
            card.hidden = !name.includes(term);
        }
        empty.hidden = !!available.querySelector(".route-person:not([hidden])");
    }
    search.hidden = false;
    search.addEventListener("input", filter);
    search.addEventListener("keydown", event => {
        if (event.key === "Enter") event.preventDefault();
    });
    add.addEventListener("toggle", () => {
        if (add.open) search.focus();
    });

    if (form.dataset.single) {
        function updateChoice() {
            const choice = form.querySelector('input[name="to"]:checked');
            const address = choice?.closest(".route-person").querySelector(".route-mail");
            preview.querySelector('[data-summary="to"]').textContent = address?.textContent || "Выберите адрес";
            preview.querySelector('[data-summary="cc"]').textContent = "Без копии";
            preview.hidden = false;
            save.disabled = !choice;
            add.hidden = !available.childElementCount;
        }
        form.addEventListener("change", updateChoice);
        window.addEventListener("pageshow", updateChoice);
        updateChoice();
        return;
    }

    function refresh() {
        const addresses = {to: [], cc: []};
        let edited = false;
        for (const card of cards) {
            const choice = card.querySelector("input:checked");
            const remove = card.querySelector('input[value="none"] + span');
            remove.textContent = choice.value === "none" ? "Без роли" : "Убрать";
            const home = card.dataset.candidate ? candidates : available;
            const list = choice.value === "none" ? home : selected;
            if (card.parentElement !== list) {
                card.hidden = false;
                list.append(card);
            }
            if (choice.value !== "none") {
                addresses[choice.value].push(card.querySelector(".route-mail").textContent);
            }
            if (!choice.defaultChecked) edited = true;
        }
        const managerOnly = form.dataset.managerIsBackup && addresses.to.length === 1 &&
            form.querySelector('input[name="role:manager"][value="to"]:checked');
        for (const role of ["to", "cc"]) {
            const target = preview.querySelector('[data-summary="' + role + '"]');
            target.replaceChildren();
            for (const address of addresses[role]) {
                const line = document.createElement("div");
                line.textContent = address;
                target.append(line);
            }
            if (!addresses[role].length) {
                target.textContent = role === "to" ? "Не выбран получатель" :
                    managerOnly ? "Куратор уже в «Кому»" : forward ? "Нужна копия куратору" : "Без копии";
            }
        }
        save.disabled = !addresses.to.length || (forward && !addresses.cc.length && !managerOnly);
        if (enable) {
            enable.hidden = edited;
            enable.disabled = edited;
            save.hidden = !edited;
            save.disabled ||= !edited;
        }
        add.hidden = available.childElementCount === 0;
        if (add.hidden) add.open = false;
        filter();
        status.textContent = enable && !edited ? "Состав получателей не изменился." :
            save.disabled ? "Заполните обязательные роли." :
            edited ? "Состав получателей изменён. Проверьте перед сохранением." :
            original ? "Получатели действующего правила." : "Правило ещё не сохранено.";
        // The lookup already shows live recipients. Preview a pending change separately.
        preview.hidden = !!preview.dataset.lookup && !edited && !enable;
    }

    // Keep the established wire format. Without formdata support the same
    // radio groups are handled natively by the server.
    form.addEventListener("formdata", event => {
        const data = event.formData;
        for (const card of cards) {
            const key = card.dataset.key;
            const name = "role:" + key;
            const role = data.get(name);
            if (role === "to" || role === "cc") data.append(role, key);
            data.delete(name);
        }
    });
    form.addEventListener("change", event => {
        if (event.target.type !== "radio") return;
        const removing = event.target.value === "none";
        const adding = available.contains(event.target);
        search.value = "";
        refresh();
        if (adding) {
            add.open = false;
            event.target.focus();
        } else if (removing && available.contains(event.target)) {
            add.querySelector("summary").focus();
        }
    });
    if (original) original.open = false;
    window.addEventListener("pageshow", refresh);
    refresh();
})();
