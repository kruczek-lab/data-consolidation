<script>
  import { onMount } from 'svelte';
  import { tick } from 'svelte';
  import { api, toast, session, checkSession } from '../lib/state.svelte.js';
  import RulesEditor from '../lib/components/RulesEditor.svelte';
  import MusicSettings from '../lib/components/MusicSettings.svelte';

  let s = $state(null);
  let safety = $state(null);
  let err = $state('');
  let junkFiles = $state('');
  let junkDirs = $state('');
  let trashDirs = $state('');

  async function load() {
    try {
      s = await api.get('/api/settings');
      junkFiles = s.junk_files.join('\n');
      junkDirs = s.junk_dirs.join('\n');
      trashDirs = s.trash_dirs.join('\n');
      err = '';
    } catch (e) {
      err = e.message;
    }
    try {
      safety = await api.get('/api/safety');
    } catch (e) {
      safety = { overall: 'fail', checks: [{ id: 'x', status: 'fail', title: "Couldn't run the safety check", detail: e.message }] };
    }
  }
  onMount(async () => {
    await load();
    if (['#rules', '#music', '#archive'].includes(location.hash)) {
      await tick();
      document.getElementById(location.hash.slice(1))?.scrollIntoView();
    }
  });

  async function save(body, msg = 'Saved.') {
    try {
      s = await api.patch('/api/settings', body);
      toast(msg);
    } catch (e) {
      toast(e.message, 'bad');
    }
  }
  const lines = (t) => t.split('\n').map((x) => x.trim()).filter(Boolean);
  async function testNtfy() {
    try {
      const r = await api.post('/api/notify/test');
      toast(r.ok ? 'Test notification sent. Check your phone.' : r.error, r.ok ? 'neutral' : 'bad');
    } catch (e) {
      toast(e.message, 'bad');
    }
  }
  async function backupNow() {
    try {
      await api.post('/api/backup');
      toast('Backing up the catalog…');
    } catch (e) {
      toast(e.message, 'bad');
    }
  }
  async function analyzeNow() {
    try {
      await api.post('/api/analyze');
      toast('Looking for duplicates…');
    } catch (e) {
      toast(e.message, 'bad');
    }
  }
  async function logout() {
    await api.post('/api/auth/logout');
    await checkSession();
  }
  const tone = { ok: 'good', info: 'neutral', warn: 'warn', fail: 'bad' };
  const word = { ok: 'OK', info: 'Info', warn: 'Check', fail: 'Problem' };
</script>

<main class="page">
  <h1>Settings</h1>
  {#if err}<p class="note bad">{err}</p>{/if}

  <section class="card stack" aria-labelledby="safe-h">
    <div class="row between">
      <h2 id="safe-h">Safety</h2>
      {#if safety}<span class="badge {tone[safety.overall]}">{safety.overall === 'ok' ? 'All good' : word[safety.overall]}</span>{/if}
    </div>
    {#if s}
      {#if s.dry_run}
        <div class="row between note neutral">
          <div>
            <p><strong>Dry run is on.</strong> Nothing is copied anywhere.</p>
            <p class="small">
              It's switched off in one place only: <strong>Start copying</strong> on the <a href="/plan">Plan</a> page,
              once you've approved an up-to-date plan.
            </p>
          </div>
          <span class="badge warn">On</span>
        </div>
      {:else}
        <div class="row between note info">
          <div>
            <p><strong>Dry run is off.</strong> The approved plan is being copied (see the <a href="/plan">Plan</a> page).</p>
            <p class="small">Turning it back on pauses copying after the file being copied; nothing half-written counts.</p>
          </div>
          <button class="btn" onclick={() => save({ dry_run: true }, 'Dry run is on. Copying is paused.')}>Turn dry run back on</button>
        </div>
      {/if}
    {/if}
    {#if safety}
      {#each safety.checks as c (c.id)}
        <div class="check-row">
          <span class="badge {tone[c.status]}">{word[c.status]}</span>
          <div class="small">
            <p><strong>{c.title}</strong></p>
            <p class="muted">{c.detail}</p>
            {#if c.fix && (c.status === 'warn' || c.status === 'fail')}<p>Fix: <code>{c.fix}</code></p>{/if}
          </div>
        </div>
      {/each}
    {:else}
      <p class="muted small">Checking…</p>
    {/if}
  </section>

  {#if s}
    <section class="card stack" aria-labelledby="scan-h">
      <h2 id="scan-h">Scanning</h2>
      <fieldset class="stack" style="border:none;margin:0;padding:0;gap:2px">
        <legend class="small" style="font-weight:600;padding:0">Hashing</legend>
        <label class="check">
          <input type="radio" name="hash" checked={s.hash_mode === 'full'} onchange={() => save({ hash_mode: 'full' })} />
          <span><strong>Read every file in full</strong> (recommended for 2–4 TB). Unreadable spots show up now, while you can
            still image the drive, and no drive ever needs reconnecting to confirm a match.</span>
        </label>
        <label class="check">
          <input type="radio" name="hash" checked={s.hash_mode === 'smart'} onchange={() => save({ hash_mode: 'smart' })} />
          <span><strong>Smart hashing:</strong> size first, then the start and end of each file, then the full file only
            for possible duplicates. Fewer reads, but you may be asked to reconnect a drive later.</span>
        </label>
      </fieldset>
      <label class="check">
        <input type="checkbox" checked={s.include_trash} onchange={(e) => save({ include_trash: e.currentTarget.checked })} />
        <span>Include the contents of trash folders ($RECYCLE.BIN, .Trashes)<br /><span class="tiny muted">Applies to the next scan of each drive.</span></span>
      </label>
      <label class="check">
        <input type="checkbox" checked={s.auto_resume} onchange={(e) => save({ auto_resume: e.currentTarget.checked })} />
        <span>Resume a paused scan automatically when its drive is plugged back in</span>
      </label>
      <label class="stack small" style="gap:4px;max-width:420px">
        <span>Time zone your old computers used (FAT drives store local time without a zone). Empty = this server's.</span>
        <input type="text" value={s.home_tz} placeholder="e.g. Europe/Berlin" onchange={(e) => save({ home_tz: e.currentTarget.value })} />
      </label>
      <details>
        <summary class="small">Junk and trash rules</summary>
        <div class="stack" style="margin-top:10px">
          <label class="stack small" style="gap:4px"><span>Junk files (listed, never read)</span><textarea bind:value={junkFiles}></textarea></label>
          <label class="stack small" style="gap:4px"><span>Junk folders (not opened)</span><textarea bind:value={junkDirs}></textarea></label>
          <label class="stack small" style="gap:4px"><span>Trash folders</span><textarea bind:value={trashDirs}></textarea></label>
          <div><button class="btn" onclick={() => save({ junk_files: lines(junkFiles), junk_dirs: lines(junkDirs), trash_dirs: lines(trashDirs) })}>Save rules</button></div>
        </div>
      </details>
    </section>

    <section class="card stack" aria-labelledby="chk-h">
      <h2 id="chk-h">Checking files for damage</h2>
      <label class="check">
        <input type="checkbox" checked={s.health_checks} onchange={(e) => save({ health_checks: e.currentTarget.checked })} />
        <span><strong>Check files while scanning</strong> (recommended). Photos, videos and music are decoded from the same read
          that fingerprints them, so drives aren't read twice. Documents get quick structure checks.</span>
      </label>
      <label class="check">
        <input type="checkbox" checked={s.video_full_decode} onchange={(e) => save({ video_full_decode: e.currentTarget.checked })} />
        <span>Decode every frame of long videos<br /><span class="tiny muted">Videos up to a minute always are. Longer ones are read in full
          and decoded at the start, middle and end; decoding all of them can take as long as watching them on an older PC.</span></span>
      </label>
      <label class="check">
        <input type="checkbox" checked={s.audio_clips} onchange={(e) => save({ audio_clips: e.currentTarget.checked })} />
        <span>Keep a 30-second clip of each song, to listen to while reviewing</span>
      </label>
      <div class="row">
        <label class="small">Preview space on this PC's SSD
          <input type="number" min="1" max="2000" value={s.preview_cache_gb} style="width:100px"
            onchange={(e) => save({ preview_cache_gb: Number(e.currentTarget.value) })} /> GB</label>
        <label class="small">Pictures decoded at once
          <input type="number" min="0" max="64" value={s.check_workers} style="width:90px"
            onchange={(e) => save({ check_workers: Number(e.currentTarget.value) })} /> (0 = automatic)</label>
      </div>
      <p class="tiny muted">When the preview space fills up, large previews of healthy files are removed first. Thumbnails, clips and
        the previews of damaged files are kept.</p>
    </section>

    <section class="card stack" aria-labelledby="dup-h">
      <h2 id="dup-h">Finding duplicates</h2>
      <label class="check">
        <input type="checkbox" checked={s.auto_analyze} onchange={(e) => save({ auto_analyze: e.currentTarget.checked })} />
        <span><strong>Look for duplicates after every scan</strong> (recommended). It works from the catalog, so the drives don't
          need to stay connected, then decides what to keep. Nothing is copied.</span>
      </label>
      <div class="row">
        <label class="small">Ignore duplicate folders with fewer than
          <input type="number" min="1" max="100000" value={s.dup_folder_min_files} style="width:90px"
            onchange={(e) => save({ dup_folder_min_files: Number(e.currentTarget.value) })} /> files</label>
        <button class="btn small" onclick={analyzeNow}>Look now</button>
      </div>
    </section>

    <section class="card stack" id="rules" aria-labelledby="rules-h">
      <h2 id="rules-h">Deciding what to keep</h2>
      <RulesEditor />
    </section>

    <section class="card stack" id="music" aria-labelledby="music-h">
      <h2 id="music-h">Music</h2>
      <MusicSettings {s} onsave={save} />
    </section>

    <section class="card stack" id="plan" aria-labelledby="plan-h">
      <h2 id="plan-h">Copy plan</h2>
      <fieldset class="stack" style="border:none;margin:0;padding:0;gap:2px">
        <legend class="small" style="font-weight:600;padding:0">Photos are laid out</legend>
        {#each [['folder', 'By year and folder name', 'Photos/2009/Christmas 2009/'], ['date', 'By year and month taken', 'Photos/2009/2009-12/'], ['origin', 'As they were on each drive', 'Photos/<drive>/My Pictures/…']] as [v, label, ex]}
          <label class="check">
            <input type="radio" name="photo_layout" checked={s.photo_layout === v} onchange={() => save({ photo_layout: v })} />
            <span><strong>{label}</strong>, for example <code>{ex}</code></span>
          </label>
        {/each}
      </fieldset>
      <p class="small muted">
        Space kept free on each archive disk, so it never fills to the brim. What doesn't fit goes on the next disk.
      </p>
      <div class="row">
        <label class="small">
          <input type="number" min="0" max="50" value={s.dest_margin_percent} style="width:80px"
            onchange={(e) => save({ dest_margin_percent: Number(e.currentTarget.value) })} /> % of the disk</label>
        <label class="small">plus
          <input type="number" min="0" max="10000" value={s.dest_margin_gb} style="width:90px"
            onchange={(e) => save({ dest_margin_gb: Number(e.currentTarget.value) })} /> GB</label>
      </div>
      <p class="small muted">
        The size of the archive disks you haven't registered yet, for planning how many the archive needs. 0 means the
        same size as the last one you registered (or 1000 GB before the first).
      </p>
      <label class="small">
        <input type="number" min="0" max="100000" value={s.archive_disk_gb} style="width:100px"
          onchange={(e) => save({ archive_disk_gb: Number(e.currentTarget.value) })} /> GB per disk</label>
    </section>

    <section class="card stack" id="archive" aria-labelledby="arc-h">
      <h2 id="arc-h">Checking the archive</h2>
      <p class="small muted">
        Every file on the archive disks is read back and compared with the hash taken when it was copied. It runs by itself
        this often, when the disk is connected; 0 means only when you press Check now on the Archive page.
      </p>
      <label class="small">Every
        <input type="number" min="0" max="365" value={s.scrub_days} style="width:90px"
          onchange={(e) => save({ scrub_days: Number(e.currentTarget.value) })} /> days</label>
    </section>

    <section class="card stack" aria-labelledby="ntfy-h">
      <h2 id="ntfy-h">Phone notifications</h2>
      <p class="small muted">
        Through ntfy: install the ntfy app, subscribe to a long random topic, and paste its address here. Messages name the
        drive only, never files.
      </p>
      <label class="stack small" style="gap:4px">
        <span>ntfy topic address</span>
        <input type="url" value={s.ntfy_url} placeholder="https://ntfy.sh/archivist-…" onchange={(e) => save({ ntfy_url: e.currentTarget.value })} />
      </label>
      {#each [['scan_finished', 'A scan finished (time to swap drives)'], ['drive_disconnected', 'A drive was unplugged during a scan'], ['drive_errors', 'A drive has health warnings or read errors'], ['backup_failed', 'A catalog backup failed'], ['copying', 'Copying needs you (swap drives, the next archive disk, one unplugged), or has finished'], ['archive', 'Checking the archive found a problem, or the monthly check passed']] as [k, text]}
        <label class="check">
          <input type="checkbox" checked={s.notify[k]} onchange={(e) => save({ notify: { ...s.notify, [k]: e.currentTarget.checked } })} />
          <span>{text}</span>
        </label>
      {/each}
      <div><button class="btn" disabled={!s.ntfy_url} onclick={testNtfy}>Send a test</button></div>
    </section>

    <section class="card stack" aria-labelledby="bk-h">
      <h2 id="bk-h">Catalog backups</h2>
      <p class="small muted">
        The catalog is backed up every night to this PC's SSD, and to the destination drive when it's connected.
      </p>
      <div class="row">
        <label class="small">Hour
          <input type="number" min="0" max="23" value={s.backup_hour} style="width:90px"
            onchange={(e) => save({ backup_hour: Number(e.currentTarget.value) })} /></label>
        <label class="small">Keep
          <input type="number" min="1" max="365" value={s.backup_keep} style="width:90px"
            onchange={(e) => save({ backup_keep: Number(e.currentTarget.value) })} /> backups</label>
      </div>
      <div><button class="btn" onclick={backupNow}>Back up now</button></div>
    </section>
  {/if}

  <section class="card row between">
    <p class="small muted">Archivist {session.version}</p>
    <button class="btn" onclick={logout}>Log out</button>
  </section>
</main>

<style>
  .check-row {
    display: flex;
    gap: 12px;
    align-items: flex-start;
  }
  .check-row .badge {
    min-width: 72px;
    justify-content: center;
  }
  .check-row > div {
    min-width: 0;       /* so a long folder path wraps instead of widening the row */
  }
</style>
