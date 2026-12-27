(() => {
    const page = document.querySelector(".decision-page");
    if (!page) return;

    // Раскрываем и сам раздел, и все родительские блоки до показа ошибки.
    function reveal(node) {
        for (let current = node; current && current !== page; current = current.parentElement) {
            if (current.tagName === "DETAILS") current.open = true;
        }
    }

    function follow() {
        const target = document.getElementById(location.hash.slice(1));
        if (!target || !page.contains(target)) return;
        // После ответа сотруднику видны и результат, и сам вопрос.
        if (target.id === "question" && document.querySelector("main > .alert[role=alert]")) {
            window.scrollTo({ top: 0, behavior: "instant" });
            return;
        }
        reveal(target);
        target.scrollIntoView({block: "start"});
    }

    page.querySelectorAll('.errorlist, .is-invalid, .alert-danger, [aria-invalid="true"]').forEach(reveal);
    page.addEventListener("invalid", event => reveal(event.target), true);
    // Повторный переход на тот же фрагмент не вызывает hashchange.
    page.addEventListener("click", event => {
        const link = event.target.closest('a[href^="#"]');
        if (link && link.hash === location.hash) follow();
    });
    window.addEventListener("hashchange", follow);
    window.addEventListener("pageshow", follow);
})();
