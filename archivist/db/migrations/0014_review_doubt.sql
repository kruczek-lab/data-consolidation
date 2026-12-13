-- Why the rules are asking about a suggestion (review_reason 'savings'), as a code the
-- Review screen can filter on: no_match (nothing else says it's a copy), not_close (doesn't
-- match closely enough), neither_better, tags_differ (identical sound, different tags),
-- lossless (a lossless file is only left out when you say so), your_rule (you switched off
-- leaving these out by themselves), always_ask (a kind that's never left out without asking).

ALTER TABLE dgroup ADD COLUMN doubt TEXT;

-- Suggestions decided before this update: the same reasons, read from their wording. The
-- next time the rules run they are set directly.
UPDATE dgroup SET doubt = CASE
    WHEN suggestion LIKE '%Lossless files are only left out when you say so%' THEN 'lossless'
    WHEN suggestion LIKE '%neither is clearly better%' THEN 'neither_better'
    WHEN suggestion LIKE '%asked to be asked%' THEN 'your_rule'
    WHEN suggestion LIKE '%tags disagree%' THEN 'tags_differ'
    WHEN suggestion LIKE '%nothing else says it''s%' THEN 'no_match'
    WHEN suggestion LIKE '%match closely enough%' THEN 'not_close'
  END
WHERE status = 'review' AND review_reason = 'savings';

UPDATE dgroup SET doubt = 'always_ask'
WHERE status = 'review' AND review_reason = 'savings' AND kind = 'near_video'
  AND EXISTS (SELECT 1 FROM dgroup_member m WHERE m.group_id = dgroup.id AND m.suggested = 'drop'
              AND m.decision <> 'drop' AND m.reason_code = 'reencode');

-- Finding a group by its stable key (your choices are stored against it).
CREATE INDEX IF NOT EXISTS dgroup_key ON dgroup(kind, key);
