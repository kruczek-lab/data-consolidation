-- Several archive disks: the archive, and its second copy, can each span a set of blank
-- disks (say, 1 TB ones). The archive fills them in order: Music, then Photos, then Files,
-- then the quarantine, keeping folders together.
--
-- * Each archive disk has a number within its set (archive disk 1, 2, 3...; second-copy
--   disk 1, 2...), and the free space it had when it was last connected, so plans can be
--   worked out while it's in a drawer.
-- * Each archive disk's second copy sits whole on one second-copy disk (copy_on), so two
--   disks of the same size pair up and a larger one holds several archive disks.
-- * Each file of a plan says which archive disk it goes on (plan_item.disk_no).

ALTER TABLE volume ADD COLUMN set_no INTEGER;          -- archive disks: 1, 2, 3... within the archive, or the second copy
ALTER TABLE volume ADD COLUMN free_bytes INTEGER;      -- archive disks: free space when it was last connected...
ALTER TABLE volume ADD COLUMN fs_bytes INTEGER;        -- ...and the size of its filesystem then
ALTER TABLE volume ADD COLUMN free_checked_at TEXT;
ALTER TABLE volume ADD COLUMN copy_on INTEGER;         -- archive disks: the second-copy disk that holds its copy

UPDATE volume SET set_no = (SELECT count(*) FROM volume v2 WHERE v2.role = volume.role AND v2.id <= volume.id)
  WHERE role IN ('destination', 'mirror');
UPDATE volume SET copy_on = (SELECT min(id) FROM volume WHERE role = 'mirror')
  WHERE role = 'destination' AND set_no = 1;

ALTER TABLE plan_item ADD COLUMN disk_no INTEGER;      -- the archive disk it goes on (1, 2, ...)
UPDATE plan_item SET disk_no = 1;                      -- plans from before: one archive disk
CREATE INDEX plan_item_disk ON plan_item(plan_id, disk_no, copy_state);
