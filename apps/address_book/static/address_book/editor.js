// "All" also covers future branches. It is not a shortcut for checking every box.
document.querySelector(".ce-branches").addEventListener("change", ({target}) => {
    if (!target.matches('input[name="branches"]:checked')) return;
    const clear = target.value === "all" ? ':not([value="all"])' : '[value="all"]';
    for (const other of target.form.querySelectorAll('input[name="branches"]' + clear)) {
        other.checked = false;
    }
});

const departmentOptions = document.querySelector(".ce-directions");
if (departmentOptions) {
    const organization = departmentOptions.form.elements.insurer;
    const split = departmentOptions.dataset.insurers.split(",");
    const updateOptions = () => {
        const visible = split.includes(organization.value);
        departmentOptions.hidden = !visible;
        departmentOptions.disabled = !visible;
    };
    organization.addEventListener("change", updateOptions);
    window.addEventListener("pageshow", updateOptions);
    updateOptions();
}
