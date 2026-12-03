-- Создать базу и пользователя проекта. Выполнить от имени postgres, например:
--   "C:\Program Files\PostgreSQL\17\bin\psql.exe" -U postgres -f scripts\create_db.sql
-- Пароль замените и впишите тот же в PG_DSN в .env.

CREATE ROLE algotrade LOGIN PASSWORD 'СМЕНИТЕ_ПАРОЛЬ';
CREATE DATABASE algotrade OWNER algotrade ENCODING 'UTF8';
