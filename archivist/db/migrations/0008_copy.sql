-- Phase 6: copying the approved plan onto the destination.
--
-- Each item of the approved plan is copied once, from whichever connected drive holds its
-- bytes, and read back from the destination before it counts as copied. What's copied is
-- recorded in archive_file (0007); these columns say how far each item has got.

ALTER TABLE plan_item ADD COLUMN copy_state TEXT;         -- NULL: still to copy | done | failed | quarantined
ALTER TABLE plan_item ADD COLUMN source_volume_id INTEGER; -- the drive the drive-swap planner reads it from
ALTER TABLE plan_item ADD COLUMN tried TEXT;              -- drives that couldn't give a good copy: ',3,7,'
ALTER TABLE plan_item ADD COLUMN copied_path TEXT;        -- where it went, when not dest_path
ALTER TABLE plan_item ADD COLUMN copied_from INTEGER;     -- the file it was read from
CREATE INDEX plan_item_copy ON plan_item(plan_id, copy_state, source_volume_id);
CREATE INDEX archive_file_source ON archive_file(source_file_id);
