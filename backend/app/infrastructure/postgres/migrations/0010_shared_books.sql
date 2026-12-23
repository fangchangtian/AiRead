ALTER TABLE ai_read_app.books
    ADD COLUMN shared_book_id text,
    ADD FOREIGN KEY (shared_book_id,version_id,index_id)
        REFERENCES ai_read_app.book_indexes(book_id,version_id,index_id),
    ADD CHECK (shared_book_id IS NULL OR (shared_book_id <> book_id AND octet_length(source)=0));

UPDATE ai_read_app.schema_version SET version=10;
