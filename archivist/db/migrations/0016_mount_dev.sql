-- The device number of each drive's mount, noted when Archivist mounts it. A drive's folder
-- counts as the drive only while it's still on that device: when a mount goes away, the folder
-- left behind is an empty folder on the system disk (see devices/mounts.py).
ALTER TABLE attached_device ADD COLUMN mount_dev INTEGER;
