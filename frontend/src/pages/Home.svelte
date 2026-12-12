<script>
  import { api, live } from '../lib/state.svelte.js';
  import { bytes, count, ago } from '../lib/format.js';
  import JobCard from '../lib/components/JobCard.svelte';
  import DeviceCard from '../lib/components/DeviceCard.svelte';

  let s = $state(null);
  let err = $state('');

  async function load() {
    try {
      s = await api.get('/api/status');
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
  const jobs = $derived(live.connected ? live.jobs : s?.active_jobs || []);
  const tone = { error: 'bad', warn: 'warn', action: 'info', info: 'neutral' };
</script>

<main class="page">
  {#if err}<p class="note bad">{err}</p>{/if}
  {#if s}
    {#if s.dev_mode}
      <p class="note info">Dev mode: these are simulated drives. Plug them in and out under <a href="/drives">Drives</a>.</p>
    {/if}
    {#if s.next_step}
      <section class="hero" aria-labelledby="next-h">
        <div class="hero-text">
          <p class="hero-label">Next step</p>
          <h1 id="next-h">{s.next_step.title}</h1>
          <p class="hero-body">{s.next_step.text}</p>
        </div>
        <a class="btn hero-btn" href={s.next_step.href}>{s.next_step.action}</a>
      </section>
    {/if}

    <section class="grid totals" aria-label="Totals">
      <div class="card">
        <p class="small muted">Drives</p>
        <p class="big num">{s.totals.drives}</p>
        <p class="small muted">{s.totals.deep_scanned} deep-scanned · {s.totals.connected} connected</p>
      </div>
      <div class="card">
        <p class="small muted">Found on all drives</p>
        <p class="big num">{bytes(s.totals.found_bytes)}</p>
        <p class="small muted">{count(s.totals.files)} files</p>
      </div>
      <div class="card">
        <p class="small muted">Without exact duplicates</p>
        <p class="big num">{bytes(s.totals.distinct_bytes)}</p>
        <p class="small muted">{bytes(s.totals.duplicate_bytes)} are exact copies{s.totals.estimate ? ' (so far)' : ''}</p>
      </div>
      <div class="card warmcard">
        <p class="small">Exists on only one drive</p>
        <p class="big num">{bytes(s.totals.only_one_drive_bytes)}</p>
        <p class="small">No other copy anywhere: most at risk</p>
      </div>
    </section>

    <div class="cols">
      <div class="stack main-col">
        {#if s.devices.length}
          {#each s.devices as d (d.kname)}
            <DeviceCard device={d} onchange={load} />
          {/each}
        {/if}
        <section class="card stack" aria-labelledby="run-h">
          <h2 id="run-h">Running now</h2>
          {#if jobs.length}
            {#each jobs as j (j.id)}
              <JobCard job={j} />
            {/each}
          {:else}
            <p class="muted">Nothing is running. Scans continue in the background even when this page is closed.</p>
          {/if}
        </section>
      </div>
      <div class="stack side-col">
        <section class="card stack" aria-labelledby="att-h">
          <h2 id="att-h">Needs a look</h2>
          {#if s.alerts.length}
            {#each s.alerts as a}
              <div class="stack" style="gap:4px">
                <p><span class="badge {tone[a.level]}">{a.title}</span></p>
                <p class="small">{a.text}</p>
                {#if a.volume_id}<p class="tiny"><a href="/drives/{a.volume_id}">Open drive</a></p>
                {:else if a.href}<p class="tiny"><a href={a.href}>{a.action}</a></p>{/if}
              </div>
            {/each}
          {:else}
            <p class="muted small">All clear.</p>
          {/if}
        </section>
        {#if s.health?.total}
          {@const hg = s.health.by_grade}
          <section class="card stack" aria-labelledby="hl-h">
            <div class="row between">
              <h2 id="hl-h">File health</h2>
              <a class="small" href="/health">Open</a>
            </div>
            <div class="hrow">
              <a href="/health" class="hcell"><span class="num big-ish" class:bad-text={hg.corrupt.files}>{count(hg.corrupt.files)}</span><span class="tiny muted">damaged</span></a>
              <a href="/health?grade=suspect" class="hcell"><span class="num big-ish" class:warn-text={hg.suspect.files}>{count(hg.suspect.files)}</span><span class="tiny muted">worth a look</span></a>
              <a href="/health?grade=healthy" class="hcell"><span class="num big-ish">{count(hg.healthy.files)}</span><span class="tiny muted">healthy</span></a>
            </div>
            {#if hg.pending.files}
              <p class="tiny muted">{count(hg.pending.files)} not checked yet: they're checked at their drive's next deep scan.</p>
            {:else if hg.corrupt.files}
              <p class="tiny muted">Nothing is discarded. Where a healthy version of a damaged photo turns up on another drive, Duplicates shows it.</p>
            {/if}
          </section>
        {/if}
        {#if s.duplicates && (s.duplicates.status.ever || s.duplicates.status.running)}
          {@const dp = s.duplicates}
          <section class="card stack" aria-labelledby="dup-h">
            <div class="row between">
              <h2 id="dup-h">Duplicates</h2>
              <a class="small" href="/duplicates">Open</a>
            </div>
            <div class="hrow" class:four={dp.music?.groups > 0}>
              <a href="/duplicates" class="hcell"><span class="num big-ish">{count(dp.folders.groups)}</span><span class="tiny muted">{dp.folders.groups === 1 ? 'folder' : 'folders'} in several places</span></a>
              <a href="/duplicates?tab=photos" class="hcell"><span class="num big-ish">{count(dp.photos.near_photo.groups)}</span><span class="tiny muted">{dp.photos.near_photo.groups === 1 ? 'photo' : 'photos'} in several versions</span></a>
              {#if dp.music?.groups}
                <a href="/duplicates?tab=songs" class="hcell"><span class="num big-ish">{count(dp.music.groups)}</span><span class="tiny muted">{dp.music.groups === 1 ? 'song' : 'songs'} in several files</span></a>
              {/if}
              <a href="/duplicates?tab=exact" class="hcell"><span class="num big-ish bytes-cell">{bytes(dp.exact.extra_bytes)}</span><span class="tiny muted">in exact copies</span></a>
            </div>
            {#if dp.status.running}
              <p class="tiny muted">Looking for duplicates now…</p>
            {:else if !dp.status.up_to_date}
              <p class="tiny muted">Out of date. They're looked for again once the current scans finish.</p>
            {:else if s.review?.status?.ever}
              <p class="tiny">{s.review.text} <a href="/review">Review</a></p>
            {/if}
          </section>
        {/if}
        {#if s.music}
          {@const mu = s.music}
          <section class="card stack" aria-labelledby="mu-h">
            <div class="row between">
              <h2 id="mu-h">Music</h2>
              <a class="small" href="/music">Open</a>
            </div>
            <div class="hrow">
              <a href="/music" class="hcell"><span class="num big-ish">{count(mu.songs)}</span><span class="tiny muted">{mu.songs === 1 ? 'song' : 'songs'} kept</span></a>
              <a href="/music" class="hcell"><span class="num big-ish">{count(mu.albums + mu.compilations)}</span><span class="tiny muted">{mu.albums + mu.compilations === 1 ? 'album' : 'albums'}</span></a>
              <a href="/music?tab=playlists" class="hcell"><span class="num big-ish">{count(mu.playlists)}</span><span class="tiny muted">{mu.playlists === 1 ? 'playlist' : 'playlists'}</span></a>
            </div>
            {#if mu.unsorted}<p class="tiny muted">{count(mu.unsorted)} without enough tags to file: <a href="/music?tab=unsorted">see them</a></p>{/if}
          </section>
        {/if}
        <section class="card stack" aria-labelledby="act-h">
          <h2 id="act-h">Recent activity</h2>
          {#each s.activity as e (e.id)}
            <p class="small"><span class="muted">{ago(e.last_ts)}</span> · {e.message}{e.count > 1 ? ` (×${e.count})` : ''}</p>
          {:else}
            <p class="muted small">Nothing yet.</p>
          {/each}
          <p class="tiny"><a href="/jobs">All jobs and history</a></p>
        </section>
      </div>
    </div>
  {:else if !err}
    <p class="muted">Loading…</p>
  {/if}
</main>

<style>
  .hero {
    background: var(--hero);
    color: var(--hero-ink);
    border-radius: 16px;
    padding: 24px;
    display: flex;
    flex-wrap: wrap;
    gap: 16px 32px;
    align-items: center;
  }
  .hero-text {
    flex: 999 1 420px;
    min-width: 0;
  }
  .hero-label {
    font-size: 13px;
    font-weight: 700;
    letter-spacing: 0.06em;
    text-transform: uppercase;
    color: var(--hero-accent);
  }
  .hero h1 {
    margin: 6px 0 8px;
  }
  .hero-body {
    color: var(--hero-muted);
  }
  .hero-btn {
    background: #fff;
    color: #1a1c1f;
    border-color: #fff;
  }
  .totals {
    grid-template-columns: repeat(auto-fit, minmax(160px, 1fr));
  }
  @media (max-width: 420px) {
    .totals {
      gap: 10px;
    }
    .totals .card {
      padding: 14px;
    }
    .totals :global(.big) {
      font-size: 24px;
    }
  }
  .warmcard {
    background: var(--warn-bg);
    border-color: var(--warn-border);
    color: var(--warn);
  }
  .cols {
    display: flex;
    flex-wrap: wrap;
    gap: 18px;
    align-items: flex-start;
  }
  .main-col {
    flex: 999 1 540px;
    min-width: 0;
  }
  .side-col {
    flex: 1 1 320px;
    min-width: 0;
  }
  .hrow {
    display: grid;
    grid-template-columns: repeat(3, minmax(0, 1fr));
    gap: 8px;
  }
  .hrow.four {
    grid-template-columns: repeat(4, minmax(0, 1fr));
  }
  @media (max-width: 520px) {
    .hrow.four {
      grid-template-columns: repeat(2, minmax(0, 1fr));
    }
  }
  .hcell {
    display: flex;
    flex-direction: column;
    padding: 8px 10px;
    border-radius: 10px;
    background: var(--surface-2);
    color: var(--ink);
    text-decoration: none;
    min-height: 44px;
    min-width: 0;
    container-type: inline-size;
  }
  .big-ish {
    font-size: 22px;
    font-weight: 650;
  }
  .bytes-cell {
    /* "16.4 MB" or "1.2 TB" in a narrow tile: smaller type, and the unit can go on the next line. */
    font-size: clamp(15px, 24cqi, 22px);
    line-height: 1.2;
  }
  .bad-text {
    color: var(--bad);
  }
  .warn-text {
    color: var(--warn);
  }
</style>
