-- 0005: chunk vectors were never read (retrieval, profiles and search use one document vector per
-- conversation) and cost most of the embed stage. Drop the stored chunk vectors for every model and the chunk
-- rows. The table stays, and conversation and project vectors are untouched. This deletes rows only; it does
-- not erase copies that may remain in the WAL, free pages or backups.
DELETE FROM embeddings WHERE owner_type = 'chunk';
DELETE FROM chunks;
