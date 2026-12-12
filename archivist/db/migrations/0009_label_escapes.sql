-- Disk names read through blkid kept its escaping ("Backup\ Plus"); they're read without it now,
-- and refreshed each time a drive connects. This fixes the ones already saved.
UPDATE volume SET fs_label = replace(fs_label, '\ ', ' ') WHERE instr(fs_label, '\ ') > 0;
