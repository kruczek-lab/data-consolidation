<script>
  import { api, live, toast } from '../lib/state.svelte.js';
  import { startScan } from '../lib/actions.js';
  import { bytes, count, date, datetime, fsName, plural } from '../lib/format.js';
  import HealthBadge from '../lib/components/HealthBadge.svelte';
  import JobCard from '../lib/components/JobCard.svelte';

  let { id } = $props();
  let d = $state(null);
  let err = $state('');
  let editing = $state(false);
  let newLabel = $state('');

  async function load() {
    try {
      d = await api.get(`/api/drives/${id}`);
      err = '';
    } catch (e) {
      err = e.message;
    }
  }
  $effect(() => {
    live.devicesRev;
    live.eventsRev;
    load();
  });

  const job = $derived(live.jobs.find((j) => j.volume_id === id) || d?.job);
  const risky = $derived(d && (d.health.verdict === 'caution' || d.health.verdict === 'at_risk'));

  async function save(body, msg) {
    try {
      d = await api.patch(`/api/drives/${id}`, body);
      toast(msg);
    } catch (e) {
      toast(e.message, 'bad');
    }
  }
  async function scan(kind) {
    if (await startScan(d, kind)) load();
  }
  function rename(e) {
    e.preventDefault();
    save({ label: newLabel }, 'Renamed.');
    editing = false;
  }
</script>

<main class="page">
  <p class="small"><a href="/drives">← All drives</a></p>
  {#if err}<p class="note bad">{err}</p>{/if}
  {#if d}
    <div class="row between" style="align-items:flex-start">
      <div class="stack" style="gap:6px;min-width:0">
        {#if editing}
          <form class="row" onsubmit={rename}>
            <input type="text" bind:value={newLabel} maxlength="80" style="max-width:360px" required />
            <button class="btn primary small">Save</button>
            <button type="button" class="btn quiet small" onclick={() => (editing = false)}>Cancel</button>
          </form>
        {:else}
          <h1 class="wrap">{d.label}
            <button class="btn quiet small" onclick={() => { newLabel = d.label; editing = true; }}>Rename</button>
          </h1>
        {/if}
        <p class="muted small">
          {[d.disk.model, d.disk.serial ? `serial ${d.disk.serial}${d.disk.serial_trusted ? '' : ' (not unique)'}` : '']
            .filter(Boolean).join(' · ')}
        </p>
        <p class="muted small">{fsName(d.fs_type)} · {bytes(d.size_bytes)}{d.fs_label ? ` · “${d.fs_label}”` : ''}</p>
      </div>
      <span class="badge {d.connected ? 'info' : 'neutral'}">{d.connected ? 'Connected' : 'Not connected'}</span>
    </div>

    {#each d.attention as a}
      <p class="note {a.kind === 'io_errors' ? 'bad' : a.kind === 'pending' || a.kind === 'music' ? 'info' : 'warn'}">{a.text}</p>
    {/each}
    {#if d.profile_note}<p class="note neutral">{d.profile_note}</p>{/if}

    <section class="grid">
      <div class="card">
        <p class="small muted">Files</p>
        <p class="big num">{count(d.file_count)}</p>
        <p class="small muted">{bytes(d.total_bytes)} · {d.scan_label}</p>
      </div>
      <div class="card">
        <p class="small muted">Only on this drive{d.unique_estimate ? ' (estimate)' : ''}</p>
        <p class="big num">{bytes(d.unique_bytes)}</p>
        <p class="small muted">Everything else here also exists on another drive.</p>
      </div>
      {#if d.health_counts?.total}
        {@const hc = d.health_counts.by_grade}
        <a class="card plain-card" href="/health?volume={d.id}{hc.corrupt.files ? '' : hc.suspect.files ? '&grade=suspect' : '&grade=healthy'}">
          <p class="small muted">File health</p>
          <p class="big num" style="color:{hc.corrupt.files ? 'var(--bad)' : 'inherit'}">{hc.corrupt.files ? `${count(hc.corrupt.files)} damaged` : 'No damage'}</p>
          <p class="small muted">
            {[hc.suspect.files ? `${count(hc.suspect.files)} worth a look` : '', `${count(hc.healthy.files)} healthy`,
              hc.pending.files ? `${count(hc.pending.files)} not checked yet` : ''].filter(Boolean).join(' · ')}
          </p>
        </a>
      {/if}
      <div class="card">
        <p class="small muted">Set aside</p>
        <p class="big num">{bytes((d.set_aside.junk_bytes || 0) + (d.set_aside.system_bytes || 0))}</p>
        <p class="small muted">
          {plural(d.set_aside.system_files, 'OS/program file')}, {plural(d.set_aside.junk_files, 'junk file')},
          {plural(d.set_aside.trash_folders, 'trash folder')} not opened
        </p>
      </div>
    </section>

    <section class="card stack" aria-labelledby="scan-h">
      <h2 id="scan-h">Scanning</h2>
      {#if job && ['running', 'paused', 'waiting_for_drive', 'queued'].includes(job.state)}
        <JobCard {job} showLabel={false} />
      {:else if d.connected}
        {#if risky && d.scan_state !== 'scanned'}
          <p class="note warn">
            {d.health.summary}. A deep scan reads every file. On a struggling drive it's safer to make a ddrescue image first,
            which reads the disk once, start to finish; the setup guide shows how. A quick inventory only reads folder listings.
          </p>
        {/if}
        <div class="row">
          <button class="btn {risky ? '' : 'primary'}" onclick={() => scan('full')}>
            {d.scan_state === 'scanned' ? 'Scan again' : 'Full scan'}
          </button>
          <button class="btn" onclick={() => scan('inventory')}>Quick inventory only</button>
          {#if d.hashing?.error}
            <button class="btn" onclick={() => scan('hash')}>Retry {d.hashing.error} unreadable files</button>
          {/if}
        </div>
        <p class="tiny muted">
          A full scan lists everything, then reads each file once to fingerprint it (BLAKE3) and, from the same read,
          checks every photo, video and song for damage. You can unplug at any point; it continues where it left off.
        </p>
      {:else}
        <p class="muted">Plug the drive in to scan it.</p>
      {/if}
      {#if d.root_dir_id}<p><a href="/browse?volume={d.id}">Browse its folders</a> · <a href="/search?volume={d.id}">Search on this drive</a></p>{/if}
    </section>

    <div class="cols">
      <section class="card stack grow" aria-labelledby="health-h">
        <h2 id="health-h">Disk health</h2>
        <div><HealthBadge health={d.health} /></div>
        {#if d.smart_details.length}
          <div class="table-box">
            <table>
              <tbody>
                {#each d.smart_details as s}
                  <tr>
                    <td><strong>{s.label}</strong>{#if s.explain}<br /><span class="tiny muted">{s.explain}</span>{/if}</td>
                    <td class="num nowrap" style="text-align:right">{s.value}</td>
                  </tr>
                {/each}
              </tbody>
            </table>
          </div>
        {:else}
          <p class="small muted">
            No health data: this adapter or card doesn't pass it through. Scans watch for read errors and slow reads
            instead, and pause if they appear.
          </p>
        {/if}
        {#if d.smart_history.length > 1}
          <p class="label">History</p>
          {#each d.smart_history as h}
            <p class="small"><span class="muted">{date(h.taken_at)}</span> · {h.summary}</p>
          {/each}
        {/if}
      </section>

      <section class="card stack grow" aria-labelledby="conn-h">
        <h2 id="conn-h">Connections</h2>
        {#each d.connections as c}
          <div class="small">
            <p><strong>{c.label}</strong>{c.measured_read_mbps ? ` · read ${c.measured_read_mbps} MB/s` : ''}</p>
            <p class="muted">{datetime(c.attached_at)}{c.detached_at ? ` to ${datetime(c.detached_at)}` : ' · still connected'}</p>
            {#if c.slow_port}<p class="tiny" style="color:var(--warn)">{c.slow_reason}</p>{/if}
          </div>
        {:else}
          <p class="muted small">Never connected.</p>
        {/each}
      </section>
    </div>

    {#if d.top_folders.length}
      <section class="card stack" aria-labelledby="top-h">
        <h2 id="top-h">Largest folders at the top</h2>
        <div class="table-box">
          <table>
            <tbody>
              {#each d.top_folders as f}
                <tr>
                  <td class="wrap"><a href="/browse?volume={d.id}&dir={f.id}">{f.name}</a>
                    {#if f.note}<br /><span class="tiny muted">{f.note}</span>{/if}
                    {#if f.scan_state === 'trash' || f.scan_state === 'junk'}<br /><span class="tiny muted">Not opened ({f.scan_state})</span>{/if}
                  </td>
                  <td class="num nowrap muted">{plural(f.n_files, 'file')}</td>
                  <td class="num nowrap" style="text-align:right">{bytes(f.n_bytes)}</td>
                </tr>
              {/each}
            </tbody>
          </table>
        </div>
      </section>
    {/if}

    {#if d.errors.length}
      <section class="card stack" aria-labelledby="err-h">
        <h2 id="err-h">Read errors</h2>
        {#each d.errors as e}
          <p class="small"><strong>{e.n}×</strong> {e.op} errors (errno {e.errno}). Latest: <span class="wrap">{e.example}</span></p>
        {/each}
      </section>
    {/if}

    <section class="card stack" aria-labelledby="opt-h">
      <h2 id="opt-h">Options</h2>
      {#if d.fs_type === 'vfat'}
        <label class="stack small" style="gap:4px;max-width:420px">
          <span>Codepage for very old short file names (437 US, 850 Western Europe, 852 Central Europe, 866 Cyrillic)</span>
          <input type="text" inputmode="numeric" value={d.codepage || '437'} maxlength="4" style="max-width:120px"
            onchange={(e) => save({ codepage: e.currentTarget.value }, 'Saved. It applies the next time the drive is plugged in.')} />
        </label>
      {/if}
      {#if d.profile}
        <label class="check">
          <input type="checkbox" checked={d.include_system}
            onchange={(e) => save({ include_system: e.currentTarget.checked }, 'Saved. Scan again to apply it.')} />
          <span>Also hash the OS and program folders on this drive<br /><span class="tiny muted">Off by default: those folders are listed, not read.</span></span>
        </label>
      {/if}
      <label class="stack small" style="gap:4px">
        <span>Notes</span>
        <textarea style="font-family:inherit;font-size:15px;min-height:70px" value={d.notes || ''}
          onchange={(e) => save({ notes: e.currentTarget.value }, 'Notes saved.')}></textarea>
      </label>
    </section>

    {#if d.jobs.length}
      <section class="card stack" aria-labelledby="hist-h">
        <h2 id="hist-h">Scan history</h2>
        {#each d.jobs as j (j.id)}
          <p class="small"><span class="muted">{datetime(j.created_at)}</span> · {j.kind_label}: {j.state_label}{j.summary ? `. ${j.summary}` : ''}</p>
        {/each}
      </section>
    {/if}
  {:else if !err}
    <p class="muted">Loading…</p>
  {/if}
</main>

<style>
  .plain-card {
    color: inherit;
    text-decoration: none;
  }
  .plain-card:hover {
    border-color: var(--border-strong);
  }
  .cols {
    display: flex;
    flex-wrap: wrap;
    gap: 18px;
    align-items: flex-start;
  }
  .grow {
    flex: 1 1 340px;
  }
</style>
