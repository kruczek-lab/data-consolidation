-- Phase 4: decisions. The resolver turns what Phase 3 found into what to keep, following
-- the rule chains in Settings. Only high confidence drops anything; everything else is
-- kept and, when it matters, offered to you as a suggestion. Your own choices win over
-- the rules and survive every re-run. Nothing here copies or deletes a file: Phase 6
-- builds the copy plan from it, and that plan needs your approval.

-- Per group: what happens, why, and whether you're asked.
ALTER TABLE dgroup ADD COLUMN status TEXT;               -- auto | review | user
ALTER TABLE dgroup ADD COLUMN review_reason TEXT;        -- savings | conflict | changed
ALTER TABLE dgroup ADD COLUMN decision_confidence TEXT;  -- high | medium | low
ALTER TABLE dgroup ADD COLUMN decided_by TEXT;           -- the rule that decided, or 'user'
ALTER TABLE dgroup ADD COLUMN decision TEXT;             -- what happens, in plain words
ALTER TABLE dgroup ADD COLUMN suggestion TEXT;           -- what the rules suggest when they aren't sure
ALTER TABLE dgroup ADD COLUMN rule_trace TEXT;           -- JSON [{rule, result, detail}]
ALTER TABLE dgroup ADD COLUMN saves_bytes INTEGER;       -- saved by the decisions as they stand
ALTER TABLE dgroup ADD COLUMN could_save INTEGER;        -- saved on top of that by accepting the suggestion
ALTER TABLE dgroup ADD COLUMN priority REAL;             -- review order: the largest, likeliest savings first
ALTER TABLE dgroup ADD COLUMN rules_version INTEGER;
CREATE INDEX dgroup_review ON dgroup(status, priority);

ALTER TABLE dgroup_member ADD COLUMN decision TEXT;      -- keep | drop | quarantine | keep_flagged
ALTER TABLE dgroup_member ADD COLUMN suggested TEXT;     -- what the rules would do with more certainty
ALTER TABLE dgroup_member ADD COLUMN reason_code TEXT;
ALTER TABLE dgroup_member ADD COLUMN reason TEXT;
ALTER TABLE dgroup_member ADD COLUMN rank INTEGER;       -- 0 = the preferred copy
ALTER TABLE dgroup_member ADD COLUMN merge_into INTEGER; -- folders: the kept copy that takes in this copy's extra files

-- Exact copies: which copy is archived. The bytes are identical, so this only decides the
-- path, name and date the archived file gets. One row per content with two or more loose
-- copies (files inside libraries and other atomic items are copied with their item).
CREATE TABLE keeper (
  content_id INTEGER NOT NULL REFERENCES content(id),
  file_id    INTEGER NOT NULL REFERENCES file(id),
  main       INTEGER NOT NULL DEFAULT 1,  -- 0: an extra copy you asked for (a folder kept twice)
  rule       TEXT NOT NULL,               -- the rule that decided, or 'user'
  copies     INTEGER NOT NULL,            -- loose copies it was chosen from
  PRIMARY KEY (content_id, file_id)
);
CREATE INDEX keeper_file ON keeper(file_id);
CREATE INDEX keeper_rule ON keeper(rule);

-- Contents that aren't simply archived. Everything else found is archived once.
CREATE TABLE outcome (
  content_id INTEGER PRIMARY KEY REFERENCES content(id),
  action     TEXT NOT NULL,               -- drop | quarantine | keep_flagged
  group_id   INTEGER,                     -- the group that decided a drop
  better_id  INTEGER,                     -- drop: the kept content that has the same picture
  rule       TEXT NOT NULL,
  reason     TEXT
);
CREATE INDEX outcome_action ON outcome(action);

-- Your decisions. They override the rules, survive re-running the duplicate search, and
-- can be undone until the files are copied. Groups are matched by their stable key.
CREATE TABLE choice (
  id          INTEGER PRIMARY KEY,
  ts          TEXT NOT NULL,
  actor       TEXT NOT NULL,              -- user | bulk | spot_check
  bulk_id     INTEGER,
  scope       TEXT NOT NULL,              -- group | content
  group_kind  TEXT NOT NULL,              -- dgroup.kind, or 'exact'
  group_key   TEXT NOT NULL,              -- dgroup.key, or the content id
  title       TEXT,                       -- what it was about, for the history list
  decisions   TEXT NOT NULL,              -- JSON {"content:12": "drop", ...} or {"keep": [file ids]}
  summary     TEXT,                       -- what it does, in plain words
  saves_bytes INTEGER,
  undone_at   TEXT
);
CREATE INDEX choice_key ON choice(group_kind, group_key);
CREATE INDEX choice_ts ON choice(ts);

-- "Apply to all similar": one choice, repeated over every group that matches a pattern.
CREATE TABLE bulk (
  id          INTEGER PRIMARY KEY,
  ts          TEXT NOT NULL,
  description TEXT NOT NULL,
  pattern     TEXT NOT NULL,              -- JSON
  n_groups    INTEGER NOT NULL,
  saves_bytes INTEGER,
  undone_at   TEXT
);

-- Rule chains and thresholds. Saving a change adds a version; the newest one is in use.
CREATE TABLE rule_set (
  id         INTEGER PRIMARY KEY,         -- the version
  created_at TEXT NOT NULL,
  rules      TEXT NOT NULL,               -- JSON
  note       TEXT
);

-- Spot-checks: a random sample of automatic decisions, one rule at a time, to see whether
-- the rules can be trusted.
CREATE TABLE spot_check (
  id          INTEGER PRIMARY KEY,
  target_kind TEXT NOT NULL,              -- group | exact
  target_key  TEXT NOT NULL,              -- "folder:<key>" or the content id
  rule_key    TEXT NOT NULL,
  title       TEXT,
  verdict     TEXT NOT NULL,              -- correct | wrong | unsure
  answered_at TEXT NOT NULL
);
CREATE INDEX spot_check_rule ON spot_check(rule_key, verdict);
