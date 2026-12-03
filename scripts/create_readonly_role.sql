-- Пользователь только для чтения: прямой SQL-доступ к свечам с другого устройства
-- (pandas.read_sql, DBeaver, Jupyter). Выполнить от имени postgres в базе algotrade:
--   psql -U postgres -d algotrade -f scripts\create_readonly_role.sql
-- Затем в pg_hba.conf разрешить подключение этого пользователя из своей сети (см. README).

CREATE ROLE ml_reader LOGIN PASSWORD 'СМЕНИТЕ_ПАРОЛЬ';
GRANT CONNECT ON DATABASE algotrade TO ml_reader;
GRANT USAGE ON SCHEMA public TO ml_reader;
GRANT SELECT ON ALL TABLES IN SCHEMA public TO ml_reader;
ALTER DEFAULT PRIVILEGES FOR ROLE algotrade IN SCHEMA public GRANT SELECT ON TABLES TO ml_reader;
