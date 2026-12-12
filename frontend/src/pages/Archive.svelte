<script>
  import { untrack } from 'svelte';
  import { api, live, toast } from '../lib/state.svelte.js';
  import { bytes, count, date, ago, plural } from '../lib/format.js';
  import JobCard from '../lib/components/JobCard.svelte';

  let o = $state(null);
  let err = $state('');
  let busy = $state(false);
  // Per disk: which list is open and what it holds, and the typed name for removing replaced files.
  let lists = $state({});
  let typed = $state({});

  const PROBLEM = {
    missing: ['Missing', 'bad'],
    mismatch: ['Changed', 'bad'],
    unreadable: ["Can't be read", 'bad'],
  };
  const ROLE = { destination: 'Destination', mirror: 'Second copy' };

  async function load() {
    try {
      o = await api.get('/api/archive');
      err = '';
    } catch (e) {
      err = e.message;
    }
  }
  // Reload when a job starts or ends, or a drive comes or goes.
  let lastJobs = null;
  $effect(() => {
    live.devicesRev;
    const now = live.jobs.map((j) => `${j.id}:${j.state}`).join(',');
    untrack(() => {
      if (now !== lastJobs || o === null) load();
      lastJobs = now;
    });
  });

  const dest = $derived(o?.disks.find((d) => d.role === 'destination'));
  const mir = $derived(o?.disks.find((d) => d.role === 'mirror'));
  // The live job (with progress) for a disk, if one is going.
  const jobFor = (d) => live.jobs.find((j) => j.volume_id === d.volume_id && ['verify', 'mirror', 'repair', 'purge'].includes(j.kind));

  async function call(path, body, done) {
    busy = true;
    try {
      await api.post(path, body);
      toast(done);
      await load();
    } catch (e) {
      toast(e.message, 'bad');
    } finally {
      busy = false;
    }
  }
  const check = (d) => call(`/api/archive/${d.volume_id}/check`, {},
    d.connected ? `Checking “${d.label}”: every file is read back.` : `“${d.label}” is checked as soon as it's connected.`);
  const repair = (d) => call(`/api/archive/${d.volume_id}/repair`, {}, `Repairing “${d.label}”…`);
  const updateMirror = () => call('/api/archive/mirror', {}, 'Updating the second copy…');
  async function purge(d) {
    await call(`/api/archive/${d.volume_id}/purge`, { confirm: typed[d.volume_id] || '' }, `Removing the replaced files from “${d.label}”…`);
    typed[d.volume_id] = '';
  }

  async function openList(d, which, offset = 0) {
    const key = `${d.volume_id}:${which}`;
    try {
      const r = await api.get(`/api/archive/${d.volume_id}/${which}${which === 'unexpected' ? '' : `?offset=${offset}`}`);
      if (offset && lists[key]) r.items = [...lists[key].items, ...r.items];
      lists[key] = r;
    } catch (e) {
      toast(e.message, 'bad');
    }
  }
  const listOf = (d, which) => lists[`${d.volume_id}:${which}`];

  function checkLine(d) {
    const c = d.last_check;
    if (!c) return d.files ? 'Not checked yet.' : '';
    if (c.state === 'running') return `Being checked: started ${ago(c.started_at)}.`;
    if (c.state === 'stopped') return `A check started ${ago(c.started_at)} was cut short. It goes on where it stopped next time.`;
    const found = c.missing + c.mismatch + c.unreadable;
    const aside = d.superseded.files ? ', replaced files included' : '';
    if (!found) return `Checked ${ago(c.finished_at)}: every file is exactly as it was copied (${count(c.ok)} read back${aside}).`;
    return `Checked ${ago(c.finished_at)}: ${plural(found, 'file')} out of ${count(c.files)} need repair.`;
  }
</script>

<main class="page">
  <div>
    <h1>Archive</h1>
    <p class="muted small">
      The disks Archivist writes to. Every file on them is read back now and then and compared with the hash taken when it
      was copied, so damage is found while a good copy still exists.
    </p>
  </div>
  {#if err}<p class="note bad">{err}</p>{/if}

  {#if o}
    {#if !dest}
      <section class="card stack">
        <h2>No archive disk yet</h2>
        <p class="small">
          Plug in the blank NTFS disk that will hold the archive. On the <a href="/drives">Drives</a> page, choose
          <strong>Use as the destination</strong>.
        </p>
      </section>
    {/if}

    {#if o.dry_run && dest}
      <p class="note warn small">
        Dry run is on, so nothing is written to these disks: checking works, but repairs, the second copy and removing
        replaced files wait until copying starts on the <a href="/plan">Plan</a> page.
      </p>
    {/if}

    <div class="cards">
      {#each o.disks as d (d.volume_id)}
        {@const job = jobFor(d)}
        {@const lc = d.last_check}
        {@const pl = listOf(d, 'problems')}
        {@const ul = listOf(d, 'unexpected')}
        {@const sl = listOf(d, 'superseded')}
        <section class="card stack" class:attention={d.problems.total > 0} aria-labelledby="disk-{d.volume_id}">
          <div class="row between">
            <div>
              <p class="label">{ROLE[d.role]}</p>
              <h2 id="disk-{d.volume_id}" class="wrap">{d.label}</h2>
            </div>
            <span class="badge {d.connected ? 'good' : 'neutral'}">{d.connected ? 'Connected' : 'Not connected'}</span>
          </div>

          <dl class="facts small">
            <div><dt>Holds</dt><dd class="num">{plural(d.files, 'file')} · {bytes(d.bytes)}</dd></div>
            {#if d.free !== null && d.free !== undefined}
              <div><dt>Free</dt><dd class="num">{bytes(d.free)} of {bytes(d.total)}</dd></div>
            {/if}
            {#if d.role === 'mirror' && d.behind}
              <div>
                <dt>Matches the destination</dt>
                <dd>
                  {#if d.behind.files}<span class="num">{plural(d.behind.files, 'file')} ({bytes(d.behind.bytes)}) still to copy</span>
                  {:else}Yes{#if d.synced_at}<span class="muted">, updated {ago(d.synced_at)}</span>{/if}{/if}
                </dd>
              </div>
            {/if}
            <div>
              <dt>Next check</dt>
              <dd>
                {#if d.next_check}{date(d.next_check)}{d.connected ? '' : ', or when next connected after that'}
                {:else if !o.scrub_days}Only when you press Check now (<a href="/settings#archive">Settings</a>)
                {:else}After the first copy{/if}
              </dd>
            </div>
          </dl>

          {#if checkLine(d)}
            <p class="small">{checkLine(d)}</p>
          {/if}

          {#if d.problems.total}
            <div class="row" style="gap:6px">
              {#each Object.entries(PROBLEM) as [k, [text, tone]]}
                {#if d.problems[k]}<span class="badge {tone}">{text}: {count(d.problems[k])}</span>{/if}
              {/each}
            </div>
            <p class="small">
              {#if d.role === 'mirror'}
                Updating the second copy copies these again from the destination.
              {:else}
                Repair puts back a good copy from {mir ? 'the second copy or ' : ''}a source drive with the same file. The
                damaged file is moved aside first, never deleted.
              {/if}
            </p>
          {/if}

          {#if lc?.unexpected}
            <p class="small muted">
              {plural(lc.unexpected, 'file')} ({bytes(lc.unexpected_bytes)}) on the disk didn't come from Archivist. They're
              left alone.
            </p>
          {/if}

          {#if d.superseded.files}
            <p class="small muted">
              {plural(d.superseded.files, 'replaced file')} ({bytes(d.superseded.bytes)}) moved aside to
              <code>_Archivist/superseded</code>.
            </p>
          {/if}

          {#if job}
            <JobCard job={job} showLabel={false} />
          {:else if d.job}
            <p class="note neutral small">{d.job.message || 'Waiting for its turn.'}</p>
          {/if}

          <div class="row">
            <button class="btn" disabled={busy || !!d.job || !d.files} onclick={() => check(d)}>Check now</button>
            {#if d.problems.total && d.role === 'destination'}
              <button class="btn primary" disabled={busy || !!d.job || o.dry_run} onclick={() => repair(d)}>Repair</button>
            {/if}
            {#if d.role === 'mirror' && (d.behind?.files || d.problems.total)}
              <button class="btn primary" disabled={busy || !!d.job || o.dry_run} onclick={updateMirror}>Update the second copy</button>
            {/if}
          </div>

          {#if d.problems.total}
            <details ontoggle={(e) => e.currentTarget.open && openList(d, 'problems')}>
              <summary class="small">Files that need repair ({count(d.problems.total)})</summary>
              {#if pl}
                <ul class="files">
                  {#each pl.items as it (it.id)}
                    <li>
                      <span class="line"><strong class="wrap">{it.path}</strong><span class="tiny muted num nowrap">{bytes(it.size)}</span></span>
                      <span class="row" style="gap:6px">
                        <span class="badge {PROBLEM[it.problem]?.[1] || 'warn'}">{PROBLEM[it.problem]?.[0] || it.problem}</span>
                        {#if it.fix.how}<span class="tiny muted">{it.fix.how}</span>
                        {:else if it.fix.now.length}<span class="tiny">Good copy on {it.fix.now.join(', ')}</span>
                        {:else if it.fix.connect.length}<span class="tiny">Connect {it.fix.connect.join(' or ')} to repair it</span>
                        {:else}<span class="tiny">No good copy is known: it stays as it is</span>{/if}
                      </span>
                    </li>
                  {/each}
                </ul>
                {#if pl.items.length < pl.total}
                  <button class="btn small" onclick={() => openList(d, 'problems', pl.items.length)}>Show more</button>
                {/if}
              {:else}<p class="tiny muted">Loading…</p>{/if}
            </details>
          {/if}

          {#if lc?.unexpected}
            <details ontoggle={(e) => e.currentTarget.open && openList(d, 'unexpected')}>
              <summary class="small">Files not from Archivist ({count(lc.unexpected)})</summary>
              {#if ul}
                <p class="tiny muted">
                  Found by the check {ago(ul.checked_at)}. Archivist never touches them; delete them yourself if you don't
                  want them.{#if ul.items.length < ul.total} The first {count(ul.items.length)} are shown.{/if}
                </p>
                <ul class="files">
                  {#each ul.items as it (it.path)}
                    <li><span class="line"><span class="wrap">{it.path}</span><span class="tiny muted num nowrap">{bytes(it.size)}</span></span></li>
                  {/each}
                </ul>
              {:else}<p class="tiny muted">Loading…</p>{/if}
            </details>
          {/if}

          {#if d.superseded.files}
            <details ontoggle={(e) => e.currentTarget.open && openList(d, 'superseded')}>
              <summary class="small">Replaced files ({count(d.superseded.files)})</summary>
              {#if sl}
                <ul class="files">
                  {#each sl.items as it (it.id)}
                    <li>
                      <span class="line"><strong class="wrap">{it.was || it.path}</strong><span class="tiny muted num nowrap">{bytes(it.size)}</span></span>
                      <span class="tiny muted wrap">{it.why}{#if it.by && it.by !== (it.was || it.path)}{' '}Now: {it.by}{/if}</span>
                    </li>
                  {/each}
                </ul>
                {#if sl.items.length < sl.total}
                  <button class="btn small" onclick={() => openList(d, 'superseded', sl.items.length)}>Show more</button>
                {/if}
                <form class="stack" style="gap:6px" onsubmit={(e) => { e.preventDefault(); purge(d); }}>
                  <p class="small">
                    To free the space, remove them for good. Only files whose replacement passed its last check are
                    removed. Type <strong>{d.label}</strong> to confirm.
                  </p>
                  <div class="row">
                    <input type="text" bind:value={typed[d.volume_id]} aria-label="Type the disk's name to confirm" maxlength="80" />
                    <button class="btn danger" disabled={busy || !!d.job || o.dry_run || (typed[d.volume_id] || '').trim() !== d.label}>
                      Remove replaced files
                    </button>
                  </div>
                </form>
              {:else}<p class="tiny muted">Loading…</p>{/if}
            </details>
          {/if}
        </section>
      {/each}

      {#if dest && !mir}
        <section class="card stack">
          <p class="label">Second copy</p>
          <h2>None yet</h2>
          <p class="small">
            A second disk kept identical to the archive means one disk failing loses nothing. Plug in a blank NTFS disk at
            least as big as <strong>{dest.label}</strong>, and on the <a href="/drives">Drives</a> page choose
            <strong>Use as the second copy</strong>. It's then updated by itself whenever both disks are connected.
          </p>
        </section>
      {/if}
    </div>
  {:else if !err}
    <p class="muted">Loading…</p>
  {/if}
</main>

<style>
  .facts {
    display: grid;
    grid-template-columns: repeat(auto-fit, minmax(150px, 1fr));
    gap: 8px 16px;
    margin: 0;
  }
  .facts dt {
    color: var(--muted);
    font-size: 13px;
  }
  .facts dd {
    margin: 0;
  }
  .files {
    list-style: none;
    margin: 8px 0 0;
    padding: 0;
    display: flex;
    flex-direction: column;
  }
  .files li {
    display: flex;
    flex-direction: column;
    gap: 4px;
    padding: 8px 0;
    border-top: 1px solid var(--border);
  }
  .line {
    display: flex;
    justify-content: space-between;
    gap: 8px;
    align-items: baseline;
  }
  details summary {
    cursor: pointer;
    min-height: 36px;
    padding: 8px 0;
  }
  input[type='text'] {
    flex: 1 1 180px;
    min-width: 0;
  }
</style>
