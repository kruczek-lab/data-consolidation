<script>
  import { untrack } from 'svelte';
  import { api, query, setQuery, route, live, toast } from '../lib/state.svelte.js';
  import { bytes, count, plural, datetime } from '../lib/format.js';
  import Thumb from '../lib/components/Thumb.svelte';

  const TABS = [
    ['browse', 'Browse'],
    ['look', 'Worth a look'],
    ['left', 'Left out'],
    ['changes', 'Changes'],
  ];
  const LISTS = [
    ['quarantine', 'Quarantine'],
    ['flagged', 'Flagged'],
    ['renamed', 'Renamed'],
    ['long', 'Long paths'],
    ['pinned', 'Already archived'],
  ];
  const LIST_TEXT = {
    quarantine: 'Damaged files with no copy known to be good. They go to _Quarantine with their original path, so nothing is thrown away.',
    flagged: 'Possibly damaged, with no better copy found: archived in their usual place, and listed in the report.',
    renamed: "Names changed so Windows can open them, or so two files don't take the same name. The original names are in the CSV and the manifest.",
    long: 'Paths longer than 250 characters. Windows Explorer may need long-path support to open them.',
    pinned: 'Already in the archive from an earlier copy: they stay exactly where they are.',
  };
  const CHANGES = [
    ['added', 'New'],
    ['moved', 'Moved'],
    ['removed', 'No longer in the plan'],
  ];
  const LAYOUTS = [
    ['folder', 'By year and folder name', 'Photos/2009/Christmas 2009/'],
    ['date', 'By year and month taken', 'Photos/2009/2009-12/'],
    ['origin', 'As they were on each drive', 'Photos/<drive>/My Pictures/…'],
  ];
  const LEVEL = { error: ['!', 'bad'], warn: ['!', 'warn'], info: ['i', 'neutral'], ok: ['✓', 'good'] };

  let o = $state(null);
  let err = $state('');
  let busy = $state(false);
  let tab = $state(query().get('tab') || 'browse');
  let folder = $state(null);
  let more = $state(false);
  let list = $state(null);
  let listKind = $state(query().get('list') || 'quarantine');
  let changeKind = $state(query().get('change') || 'added');
  let changes = $state(null);
  let q = $state('');
  let found = $state(null);
  let searchTimer;

  const plan = $derived(o?.plan);
  const pid = $derived(plan?.id);
  const s = $derived(plan?.summary);
  const path = $derived(new URLSearchParams(route.search).get('path') || '');
  const compared = $derived(!!(plan?.changes && o?.approved));

  async function load() {
    try {
      o = await api.get('/api/plan');
      err = '';
    } catch (e) {
      err = e.message;
    }
  }
  async function loadFolder(id, p, offset = 0) {
    if (!id) return;
    try {
      const r = await api.get(`/api/plan/${id}/browse?path=${encodeURIComponent(p)}&offset=${offset}`);
      if (offset && folder) folder = { ...r, files: [...folder.files, ...r.files] };
      else folder = r;
    } catch (e) {
      folder = null;
      if (p) setQuery({ path: null });
      else err = e.message;
    } finally {
      more = false;
    }
  }
  async function loadList(id, kind, offset = 0) {
    if (!id) return;
    try {
      const r = await api.get(`/api/plan/${id}/list/${kind}?offset=${offset}`);
      list = offset && list ? { ...r, items: [...list.items, ...r.items] } : r;
    } catch (e) {
      toast(e.message, 'bad');
    }
  }
  async function loadChanges(id, kind, offset = 0) {
    if (!id) return;
    try {
      const r = await api.get(`/api/plan/${id}/changes/${kind}?offset=${offset}`);
      changes = offset && changes ? { ...r, items: [...changes.items, ...r.items] } : r;
    } catch (e) {
      toast(e.message, 'bad');
    }
  }

  // Reload when a job starts or ends: the plan is made by a job, and made again after scans and decisions.
  let lastJobs = null;
  $effect(() => {
    const now = live.jobs.map((j) => `${j.id}:${j.state}`).join(',');
    untrack(() => {
      if (now !== lastJobs) load();
      lastJobs = now;
    });
  });
  $effect(() => {
    const id = pid;
    const t = tab;
    const p = path;
    const lk = listKind;
    const ck = changeKind;
    untrack(() => {
      if (t === 'browse') loadFolder(id, p);
      else if (t === 'look') loadList(id, lk);
      else if (t === 'changes') loadChanges(id, ck);
    });
  });

  function pick(id) {
    tab = id;
    q = '';
    found = null;
    setQuery({ tab: id === 'browse' ? null : id, path: null });
  }
  function folderHref(p) {
    return '/plan' + (p ? `?path=${encodeURIComponent(p)}` : '');
  }
  function onSearch() {
    clearTimeout(searchTimer);
    searchTimer = setTimeout(async () => {
      if (q.trim().length < 2 || !pid) {
        found = null;
        return;
      }
      try {
        found = await api.get(`/api/plan/${pid}/search?q=${encodeURIComponent(q.trim())}`);
      } catch (e) {
        toast(e.message, 'bad');
      }
    }, 250);
  }

  async function makePlan() {
    busy = true;
    try {
      await api.post('/api/plan/build');
      toast('Making the plan. It reads the whole catalog, so a big one takes a minute or two.');
      await load();
    } catch (e) {
      toast(e.message, 'bad');
    } finally {
      busy = false;
    }
  }
  async function approve() {
    const text =
      `Approve this plan? ${count(s.files)} files (${bytes(s.bytes)}) in the archive, ` +
      `${count(s.new_files)} of them to copy (${bytes(s.new_bytes)}).\n\n` +
      'Approving copies nothing by itself: copying also needs dry run switched off.';
    if (!confirm(text)) return;
    busy = true;
    try {
      o = await api.post(`/api/plan/${pid}/approve`);
      toast('Plan approved. Nothing has been copied.', 'good');
    } catch (e) {
      toast(e.message, 'bad');
      load();
    } finally {
      busy = false;
    }
  }
  async function setLayout(v) {
    try {
      await api.patch('/api/settings', { photo_layout: v });
      toast('Photos will be laid out that way. The plan is being made again.');
      load();
    } catch (e) {
      toast(e.message, 'bad');
    }
  }

  const tiles = $derived(
    s
      ? [
          ['photos', 'Photos', s.sections.photos],
          ['music', 'Music', s.sections.music],
          ['files', 'Files', s.sections.files],
          ['quarantine', '_Quarantine', s.sections.quarantine],
        ]
      : [],
  );
  const leftOutTotal = $derived(plan ? plan.left_out.reduce((a, x) => a + x.files, 0) : 0);
  const changeTotal = $derived(plan?.changes ? plan.changes.added + plan.changes.moved + plan.changes.removed : 0);
</script>

<main class="page">
  <div class="stack" style="gap:6px">
    <h1>Plan</h1>
    <p class="muted small">
      Where every file goes in the archive, and what's left out and why. Nothing is copied until you approve a plan and
      switch dry run off. The plan follows your decisions: it's made again by itself when scans or decisions change.
    </p>
  </div>
  {#if err}<p class="note bad">{err}</p>{/if}

  {#if o && !plan}
    {#if o.building}
      <p class="card">Making the plan… <span class="muted small">It reads the whole catalog; see <a href="/jobs">Jobs</a>.</span></p>
    {:else if !o.can_build}
      <p class="card muted">{o.why_not}</p>
    {:else}
      <section class="card stack">
        <h2>Make the copy plan</h2>
        <p class="small">
          Archivist works out where each kept file goes: photos by year and folder, music by artist and album, everything
          else in its own folders under the drive's name. You can look through the whole plan before anything is copied.
        </p>
        <div class="row"><button class="btn primary" disabled={busy} onclick={makePlan}>Make the plan</button></div>
      </section>
    {/if}
  {:else if plan}
    <section class="card stack hero" class:attention={plan.state === 'ready' && !plan.can_approve}>
      <div class="stack" style="gap:4px">
          {#if plan.state === 'approved'}
            <span class="badge good">Approved {datetime(plan.approved_at)}</span>
          {:else if o.building || plan.stale}
            <span class="badge warn">Being made again</span>
          {:else if plan.can_approve}
            <span class="badge info">Ready to approve</span>
          {:else}
            <span class="badge bad">Can't be approved yet</span>
          {/if}
          <p class="big"><strong class="num">{count(s.files)}</strong> files · <span class="num">{bytes(s.bytes)}</span> in the archive</p>
          <p class="small">
            {#if s.new_files === s.files}All of it to copy.{:else}<span class="num">{count(s.new_files)}</span> new to copy
              ({bytes(s.new_bytes)}); the rest is already in the archive.{/if}
            {#if leftOutTotal}<span class="muted"> {plural(leftOutTotal, 'file')} left out on purpose.</span>{/if}
          </p>
          <p class="tiny muted">Made {datetime(plan.created_at)}</p>
      </div>
      <div class="row">
        {#if plan.state === 'ready'}
          <button class="btn primary" disabled={busy || !plan.can_approve} onclick={approve}>Approve this plan</button>
        {/if}
        <a class="small" href="/api/plan/{plan.id}/plan.html" target="_blank" rel="noopener">Open the report</a>
        <a class="small" href="/api/plan/{plan.id}/plan.csv" download>Download every file (CSV)</a>
      </div>
      {#if plan.state === 'ready' && plan.why_not}<p class="note warn small">{plan.why_not}</p>{/if}
      {#if plan.state === 'approved'}
        <p class="note info small">
          {#if o.dry_run}Dry run is on: nothing has been copied. Copying arrives with the next update of Archivist; it will
            copy exactly this plan, and only once you switch dry run off.{:else}Dry run is off.{/if}
        </p>
      {/if}
      {#if compared}
        <p class="small">
          Compared with the plan you approved {datetime(o.approved.approved_at)}:
          {#if changeTotal}
            {count(plan.changes.added)} new, {count(plan.changes.moved)} moved, {count(plan.changes.removed)} no longer in it.
            <button class="linkish" onclick={() => pick('changes')}>See the changes</button>
          {:else}no changes.{/if}
        </p>
      {/if}
      {#if o.destination}
        <p class="small muted">
          Destination: <strong>{o.destination.label}</strong>
          {#if o.destination.connected}
            · {bytes(o.destination.free)} free of {bytes(o.destination.size)}
          {:else}
            · not connected
          {/if}
        </p>
      {/if}
    </section>

    {#if tab === 'browse' && !path && plan.preflight.length}
      <section class="card stack" style="gap:10px">
        <h2>Before copying</h2>
        <ul class="checks">
          {#each plan.preflight as c (c.key)}
            <li>
              <span class="mark {LEVEL[c.level][1]}" aria-label={c.level}>{LEVEL[c.level][0]}</span>
              {#if c.level === 'info'}
                <details class="grow note-item">
                  <summary><strong class="small">{c.title}</strong></summary>
                  <span class="small muted">{c.text}</span>
                  {#if c.examples?.length}{#each c.examples as x}<span class="tiny muted wrap ex">{x}</span>{/each}{/if}
                </details>
              {:else}
                <span class="grow">
                  <strong class="small">{c.title}</strong>
                  <span class="small muted">{c.text}</span>
                  {#if c.examples?.length}
                    <details>
                      <summary class="tiny">Examples</summary>
                      {#each c.examples as x}<span class="tiny muted wrap ex">{x}</span>{/each}
                    </details>
                  {/if}
                </span>
              {/if}
            </li>
          {/each}
        </ul>
      </section>
    {/if}

    {#if tab === 'browse' && !path}
    <div class="tiles">
      {#each tiles as [key, name, sec]}
        <a class="tile" href={folderHref(sec.files ? (key === 'quarantine' ? '_Quarantine' : name) : '')} onclick={() => (tab = 'browse')}>
          <span class="small">{name}</span>
          <span class="big num">{count(sec.files)}</span>
          <span class="tiny">{bytes(sec.bytes)}</span>
        </a>
      {/each}
    </div>

    <section class="stack" style="gap:6px">
      <h2 class="small">Photos are laid out</h2>
      <div class="chips" role="group" aria-label="Photo layout">
        {#each LAYOUTS as [v, label, ex]}
          <button class="chip" aria-pressed={o.photo_layout === v}
            onclick={() => o.photo_layout !== v && setLayout(v)} title={ex}>{label}</button>
        {/each}
      </div>
      <p class="tiny muted">
        For example <code>{LAYOUTS.find((l) => l[0] === o.photo_layout)?.[2]}</code>.
        {#if s.photo_estimated || s.photo_undated}{s.photo_estimated ? `${plural(s.photo_estimated, 'folder')} got a year from file dates. ` : ''}{s.photo_undated ? `${plural(s.photo_undated, 'folder')} had no date and go to Photos/_Undated.` : ''}{/if}
      </p>
    </section>
    {/if}

    <div class="chips" role="group" aria-label="Plan">
      {#each TABS as [id, name]}
        {#if id !== 'changes' || compared}
          <button class="chip" aria-pressed={tab === id} onclick={() => pick(id)}>{name}</button>
        {/if}
      {/each}
    </div>

    {#if tab === 'browse'}
      <label class="search">
        <span class="sr-only">Search the plan</span>
        <input type="search" placeholder="Search by file or folder name" bind:value={q} oninput={onSearch} />
      </label>
      {#if found}
        <section class="card stack" style="gap:6px">
          <h2 class="small">{found.items.length ? `${plural(found.items.length, 'file')} found${found.more ? ' (the first 200)' : ''}` : 'Nothing found'}</h2>
          <ul class="files">
            {#each found.items as it (it.id)}{@render fileRow(it, true)}{/each}
          </ul>
        </section>
      {:else if folder}
        <nav class="crumbs small" aria-label="Folder">
          {#each folder.crumbs as c, i}
            {#if i}<span aria-hidden="true">/</span>{/if}
            <a href={folderHref(c.path)} aria-current={c.path === folder.path ? 'page' : undefined}>{c.name}</a>
          {/each}
          <span class="tiny muted num">· {plural(folder.folder.files, 'file')}, {bytes(folder.folder.bytes)}</span>
        </nav>
        {#if folder.folders.length}
          <ul class="folders card">
            {#each folder.folders as f (f.path)}
              <li>
                <a href={folderHref(f.path)}>
                  <span class="grow wrap">
                    <strong>{f.name}</strong>
                    <span class="tiny muted num">
                      {plural(f.files, 'file')} · {bytes(f.bytes)}{#if f.new_files !== f.files} · {count(f.new_files)} new{/if}
                    </span>
                  </span>
                  <span class="chev" aria-hidden="true">›</span>
                </a>
              </li>
            {/each}
          </ul>
        {/if}
        {#if folder.files.length}
          <section class="card stack" style="gap:6px">
            <ul class="files">
              {#each folder.files as it (it.id)}{@render fileRow(it, false)}{/each}
            </ul>
            {#if folder.files.length < folder.files_total}
              <button class="btn small" disabled={more} onclick={() => { more = true; loadFolder(pid, path, folder.files.length); }}>
                Show more ({count(folder.files_total - folder.files.length)} left)
              </button>
            {/if}
          </section>
        {/if}
      {:else}
        <p class="muted">Loading…</p>
      {/if}
    {:else if tab === 'look'}
      <div class="chips" role="group" aria-label="List">
        {#each LISTS as [k, name]}
          <button class="chip" aria-pressed={listKind === k} onclick={() => { listKind = k; setQuery({ list: k }); }}>{name}</button>
        {/each}
      </div>
      <p class="small muted">{LIST_TEXT[listKind]}</p>
      {#if list && list.kind === listKind}
        {#if !list.total}
          <p class="card muted">None.</p>
        {:else}
          <section class="card stack" style="gap:6px">
            <p class="tiny muted">{plural(list.total, 'file')}</p>
            <ul class="files">
              {#each list.items as it (it.id)}{@render fileRow(it, true)}{/each}
            </ul>
            {#if list.items.length < list.total}
              <button class="btn small" onclick={() => loadList(pid, listKind, list.items.length)}>Show more</button>
            {/if}
          </section>
        {/if}
      {/if}
    {:else if tab === 'left'}
      <p class="small muted">
        What isn't copied, and why. Nothing is left out silently: each is listed in the report kept in the archive.
        Identical copies aren't counted here: they're simply archived once.
      </p>
      {#if plan.left_out.length}
        <div class="card table-box">
          <table>
            <thead><tr><th>Why</th><th class="num">Files</th><th class="num">Size</th></tr></thead>
            <tbody>
              {#each plan.left_out as x (x.key)}
                <tr><td class="wrap">{x.text}</td><td class="num">{count(x.files)}</td><td class="num nowrap">{bytes(x.bytes)}</td></tr>
              {/each}
            </tbody>
          </table>
        </div>
        <p class="tiny muted">
          Worse copies are decided on the <a href="/review">Review</a> page. Trash and old music players' files can be
          included in <a href="/settings">Settings</a>.
        </p>
      {:else}
        <p class="card muted">Nothing.</p>
      {/if}
    {:else if tab === 'changes'}
      <div class="chips" role="group" aria-label="Changes">
        {#each CHANGES as [k, name]}
          <button class="chip" aria-pressed={changeKind === k} onclick={() => { changeKind = k; setQuery({ change: k }); }}>
            {name} ({count(plan.changes[k])})
          </button>
        {/each}
      </div>
      {#if changes && changes.kind === changeKind}
        {#if !changes.total}
          <p class="card muted">None.</p>
        {:else}
          <section class="card stack" style="gap:6px">
            <ul class="files">
              {#each changes.items as it (it.id)}{@render fileRow(it, true)}{/each}
            </ul>
            {#if changes.items.length < changes.total}
              <button class="btn small" onclick={() => loadChanges(pid, changeKind, changes.items.length)}>Show more</button>
            {/if}
          </section>
        {/if}
      {/if}
    {/if}
  {:else if !err}
    <p class="muted">Loading…</p>
  {/if}
</main>

{#snippet fileRow(it, showPath)}
  <li class="file">
    {#if it.thumb}<Thumb hex={it.hex} has={it.thumb} size={44} />{/if}
    <span class="grow">
      <span class="line">
        <strong class="wrap">{it.name}</strong>
        <span class="tiny muted num nowrap">{bytes(it.size)}</span>
      </span>
      {#if showPath}<span class="tiny wrap">{it.path}</span>{/if}
      {#if it.was}<span class="tiny muted wrap">Was {it.was}</span>{/if}
      <span class="tiny muted wrap">From {it.from_drive} · {it.from_path}</span>
      {#if it.flagged || it.renamed || it.pinned || it.section === 'quarantine'}
        <span class="row" style="gap:4px">
          {#if it.section === 'quarantine'}<span class="badge bad">Quarantine</span>{/if}
          {#if it.flagged}<span class="badge warn">Possibly damaged</span>{/if}
          {#if it.renamed}<span class="badge neutral">Renamed: {it.renamed_text}</span>{/if}
          {#if it.pinned}<span class="badge good">Already archived</span>{/if}
        </span>
      {/if}
    </span>
  </li>
{/snippet}

<style>
  .hero .big {
    font-size: 20px;
  }
  .hero .badge {
    align-self: flex-start;
  }
  .note-item summary {
    color: var(--ink);
    min-height: 24px;
  }
  .note-item[open] summary {
    margin-bottom: 2px;
  }
  .checks,
  .files {
    list-style: none;
    margin: 0;
    padding: 0;
    display: flex;
    flex-direction: column;
  }
  .checks {
    gap: 12px;
  }
  .checks li {
    display: flex;
    gap: 10px;
    align-items: flex-start;
  }
  .checks .grow,
  .note-item[open],
  .file .grow {
    display: flex;
    flex-direction: column;
    gap: 2px;
  }
  .ex {
    display: block;
  }
  details summary {
    cursor: pointer;
    color: var(--accent-ink);
    min-height: 28px;
  }
  .file {
    display: flex;
    gap: 10px;
    align-items: flex-start;
    padding: 8px 0;
  }
  .file + .file {
    border-top: 1px solid var(--border);
  }
  .file .line {
    display: flex;
    gap: 10px;
    align-items: baseline;
    justify-content: space-between;
  }
  .grow {
    flex: 1 1 auto;
    min-width: 0;
  }
  .mark {
    flex: none;
    width: 24px;
    height: 24px;
    border-radius: 999px;
    display: inline-flex;
    align-items: center;
    justify-content: center;
    font-size: 13px;
    font-weight: 700;
  }
  .mark.good {
    color: var(--good);
    background: var(--good-bg);
  }
  .mark.warn {
    color: var(--warn);
    background: var(--warn-bg);
  }
  .mark.bad {
    color: var(--bad);
    background: var(--bad-bg);
  }
  .mark.neutral {
    color: var(--ink-2);
    background: var(--surface-2);
  }
  .tiles {
    display: grid;
    grid-template-columns: repeat(auto-fit, minmax(150px, 1fr));
    gap: 10px;
  }
  .tile {
    display: flex;
    flex-direction: column;
    gap: 2px;
    padding: 12px 16px;
    border-radius: var(--radius);
    border: 1px solid var(--border);
    background: var(--surface);
    color: var(--ink);
    text-decoration: none;
  }
  .tile:hover {
    background: var(--surface-2);
  }
  .tile .big {
    font-size: 24px;
  }
  .search input {
    width: 100%;
    max-width: 520px;
  }
  .crumbs {
    display: flex;
    flex-wrap: wrap;
    gap: 6px;
    align-items: baseline;
  }
  .crumbs a[aria-current='page'] {
    color: var(--ink);
    font-weight: 650;
    text-decoration: none;
  }
  .folders {
    list-style: none;
    margin: 0;
    padding: 4px 0;
  }
  .folders li + li {
    border-top: 1px solid var(--border);
  }
  .folders a {
    display: flex;
    align-items: center;
    gap: 12px;
    padding: 10px 16px;
    color: var(--ink);
    text-decoration: none;
    min-height: 48px;
  }
  .folders a:hover {
    background: var(--surface-2);
  }
  .folders .grow {
    display: flex;
    flex-direction: column;
    gap: 1px;
  }
  .chev {
    color: var(--muted);
    font-size: 20px;
  }
  .linkish {
    border: 0;
    background: none;
    padding: 0;
    font: inherit;
    color: var(--accent-ink);
    text-decoration: underline;
    cursor: pointer;
  }
  .nowrap {
    white-space: nowrap;
  }
  .sr-only {
    position: absolute;
    width: 1px;
    height: 1px;
    overflow: hidden;
    clip: rect(0 0 0 0);
  }
  @media (max-width: 420px) {
    .tiles {
      grid-template-columns: repeat(2, minmax(0, 1fr));
    }
  }
</style>
