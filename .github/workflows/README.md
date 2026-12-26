# GitHub Actions

Источник — [deploy.yml](deploy.yml), сверено 2026-11-11. Изменения учтены по `ffa5940` от 24 декабря 2026 года.
`Deploy to Production` запускается при push в `main` и вручную.
Последовательность: `validate → test → build → deploy`; `notify` пишет итог
в Actions, при ошибке deploy запускается `rollback`.
После основного pytest выполняется отдельный набор блокировок на PostgreSQL 15.
При ручном запуске `activate=true` по умолчанию. При `activate=false` CI
готовит проверенный артефакт и пропускает deploy и rollback.
До активации проверьте [ограничения разового допуска](../../docs/DEPLOYMENT.md#разовая-проверка-ответа).

- [Деплой, Compose, подготовка сервера и recovery](../../docs/DEPLOYMENT.md).
- [Установка SSH-доступа и подключение GitHub Actions](../../docs/SECURITY.md).
- [Параметры CI и окружения](../../docs/ENVIRONMENT_VARIABLES.md#параметры-compose-bash-и-ci).
- [Проверка работающего образа и сервисов](../../docs/MONITORING.md).
- [Ротация ключей и паролей](../../docs/SECRETS_ROTATION.md).
