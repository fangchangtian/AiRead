-- 001_books_jobs.sql
-- 目标：把「§9.2 上传管线」需要的 books 新列与 book_jobs 表补到 PostgreSQL。
--
-- 适用：public.books 已存在（旧结构）但还没有 user_id / ingest_error / skill_config，
--       且还没有 book_jobs。
--
-- 执行顺序（当前 AI_read 库的 books 属主是 postgres，AI_read 无权限）：
--   1) 用 postgres 账号执行一次：
--        ALTER TABLE public.books OWNER TO "AI_read";
--   2) 用应用账号（.env 的 DB_USER=AI_read）执行本文件：
--        psql -U AI_read -d AI_read -f migrations/001_books_jobs.sql
--
-- 如果坚持用 postgres 执行本文件，最后需要再把 book_jobs 的属主交给 AI_read：
--   ALTER TABLE public.books OWNER TO "AI_read";
--   ALTER TABLE public.book_jobs OWNER TO "AI_read";
--
-- 说明：user_id 回填值 'legacy' 只影响脚本执行前就存在的旧行；当前库 books 为 0 行，
--       不会产生实际数据。生产环境请按真实归属回填后再 SET NOT NULL。

BEGIN;

-- ---------------------------------------------------------------------------
-- 1. books：补齐 service 需要的列
-- ---------------------------------------------------------------------------

ALTER TABLE public.books
    ADD COLUMN IF NOT EXISTS user_id varchar(64),
    ADD COLUMN IF NOT EXISTS ingest_error jsonb,
    ADD COLUMN IF NOT EXISTS skill_config jsonb;

-- 旧行兜底；当前 0 行时为空操作。
UPDATE public.books
SET user_id = 'legacy'
WHERE user_id IS NULL;

ALTER TABLE public.books
    ALTER COLUMN user_id SET NOT NULL;

-- 与 ORM 的 index=True / Index("ix_books_user_sha256", ...) 对齐。
-- 旧表的 idx_books_status 已覆盖 status，不重复建。
CREATE INDEX IF NOT EXISTS ix_books_user_id
    ON public.books (user_id);

CREATE INDEX IF NOT EXISTS ix_books_user_sha256
    ON public.books (user_id, file_sha256);

-- ---------------------------------------------------------------------------
-- 2. book_jobs：ingest / reingest / purge 异步任务表
-- ---------------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS public.book_jobs (
    id varchar(32) PRIMARY KEY,
    book_id varchar(32) NOT NULL
        REFERENCES public.books (id) ON DELETE CASCADE,
    type varchar(20) NOT NULL,
    stage varchar(20) NOT NULL DEFAULT 'parse',
    progress integer NOT NULL DEFAULT 0,
    mode varchar(10) NOT NULL DEFAULT 'resume',
    error jsonb,
    started_at timestamptz,
    finished_at timestamptz,
    created_at timestamptz NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at timestamptz NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX IF NOT EXISTS ix_book_jobs_book_id
    ON public.book_jobs (book_id);

CREATE INDEX IF NOT EXISTS ix_book_jobs_book_created
    ON public.book_jobs (book_id, created_at);

COMMIT;
