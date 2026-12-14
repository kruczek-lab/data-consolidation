-- Old media players' copies of album art (Windows Media Player's AlbumArt_{…}_Large.jpg next to
-- the songs) no longer decide another picture's fate: a picture kept as an album's Folder.jpg
-- could be left out as a re-saved copy of such a file on another drive, which the plan leaves
-- out too. Decide again with the new rule (the worker does it, as after an update).
UPDATE meta SET value = 'pending' WHERE key = 'resolved_rev';
