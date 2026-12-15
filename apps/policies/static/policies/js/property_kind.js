document.addEventListener("DOMContentLoaded", () => {
    const kind = document.getElementById("id_property_kind");
    const label = document.querySelector('label[for="id_client"]');
    if (!kind || !label) return;

    const update = () => {
        label.textContent = kind.value === "seized" ? "Клиент для учёта:" : "Лизингополучатель:";
        if (button) button.hidden = kind.value !== "seized";
    };

    const button = kind.dataset.seizedClient ? document.createElement("button") : null;
    if (button) {
        button.type = "button";
        button.textContent = "Заполнить реквизиты Альянс-Лизинга";
        kind.insertAdjacentElement("afterend", button);
        button.addEventListener("click", () => {
            for (const [name, value, text] of [
                ["client", kind.dataset.seizedClient, "ЗАО «Альянс-Лизинг»"],
                ["policyholder", kind.dataset.seizedPolicyholder, "ЗАО «Альянс-Лизинг»"],
                ["insurance_type", kind.dataset.seizedInsuranceType, "Имущество"],
            ]) {
                const select = document.getElementById("id_" + name);
                if (!select || select.disabled) continue;
                if (!Array.from(select.options).some(option => option.value === value)) {
                    select.add(new Option(text, value));
                }
                select.value = value;
                django.jQuery(select).trigger("change");
            }
        });
    }
    kind.addEventListener("change", update);
    update();
});
