-- Writing the tags a song lacked into its archived copy (Settings → Music, off by default).
-- plan_item.tags: the tags this item's copy gets, as JSON {field: value}; NULL = copied unchanged.
-- archive_file.tags: the tags that were written into the copy on the disk; NULL = the copy is
-- byte-for-byte the original (its blake3 is then the content's). With tags, blake3 is the
-- tagged copy's own, and the original's sound was checked against it when it was copied.
ALTER TABLE plan_item ADD COLUMN tags TEXT;
ALTER TABLE archive_file ADD COLUMN tags TEXT;
