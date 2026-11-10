-- Parser fixture only: no external or copyrighted corpus text.
BEGIN;
SET client_encoding = 'UTF8';
SELECT pg_catalog.set_config('search_path', '', false);
INSERT INTO "public"."source_document" (name, id, contents) VALUES
 ('Bird''s guide; (edition)', '1', $body$line one;
line two '' ( ) $body$),
 (E'Escapes\n\t\u0410\x42\\\'','2',NULL);
/* outer /* inner */ comment */
UPDATE public.knowledge_base_chunks SET embedding_qwen3_embedding_4b = '[1e-2, -2.0, +3]'::public.vector WHERE id = '9'::bigint;
UPDATE "knowledge_base_chunks" SET "embedding_qwen3_embedding_4b" = ARRAY[1,-2e+1,3.0] WHERE id = 3;
COMMIT;
