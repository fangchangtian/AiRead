-- 使用应用数据库账号建表，或在迁移后由表所有者给应用账号授权。
-- 本地 .env 的 DB_USER 为 AI_read 时执行：
-- GRANT SELECT, INSERT, UPDATE ON TABLE public.book_id_counters TO "AI_read";
BEGIN;

ALTER TABLE public.books ALTER COLUMN id TYPE text;
ALTER TABLE public.book_jobs ALTER COLUMN book_id TYPE text;
ALTER TABLE public.book_chunks ALTER COLUMN book_id TYPE text;

CREATE TABLE IF NOT EXISTS public.book_id_counters (
    user_id varchar(64) PRIMARY KEY,
    last_number bigint NOT NULL
);

COMMIT;
