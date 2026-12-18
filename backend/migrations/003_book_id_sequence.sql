-- 由 PostgreSQL 为所有用户分配唯一书籍编号。
-- 已有书籍 ID 保持原值，应用会跳过已经占用的编号。
CREATE SEQUENCE IF NOT EXISTS public.book_id_seq AS bigint START WITH 1;
