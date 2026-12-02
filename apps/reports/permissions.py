"""Доступ к отдельным выгрузкам отчётов."""

INGOSSTRAKH_RECONCILIATION_PERMISSION = "reports.export_ingosstrakh_reconciliation"


def can_export_ingosstrakh_reconciliation(user):
    """Сверку с Ингосстрахом формируют суперпользователь и уполномоченный администратор.

    Обычный пользователь не получает выгрузку, даже если право назначено ему
    напрямую или через группу. Неактивная и анонимная учётки тоже не получают.
    """
    if not user.is_authenticated or not user.is_active:
        return False

    return user.is_superuser or (
        user.is_staff and user.has_perm(INGOSSTRAKH_RECONCILIATION_PERMISSION)
    )
