<script>
  import { untrack } from 'svelte';
  import { api, query, setQuery, route, live, toast } from '../lib/state.svelte.js';
  import { bytes, count, plural, datetime, duration, around } from '../lib/format.js';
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
  let problems = $state(null);

  const plan = $derived(o?.plan);
  const pid = $derived(plan?.id);
  const s = $derived(plan?.summary);
  const path = $derived(new URLSearchParams(route.search).get('path') || '');
  const compared = $derived(!!(plan?.changes && o?.approved));
  const c = $derived(o?.copy);
  // The running copy job's progress comes live; the rest is reloaded when a job starts or ends.
  const running = $derived(live.jobs.find((j) => (j.kind === 'copy' || j.kind === 'finish') && j.state === 'running'));
  const doneFiles = $derived(c ? c.done_files : 0);
  // How long copying will take: the drive being copied counts live, the rest as of the last reload.
  const copyingFrom = $derived(running?.kind === 'copy' ? running : null);
  const capital = (t) => t.charAt(0).toUpperCase() + t.slice(1);
  function driveSeconds(d) {
    const live = copyingFrom && d.volume_id === copyingFrom.volume_id ? copyingFrom.progress?.eta_seconds : null;
    return live ?? d.seconds;
  }
  const secondsLeft = $derived.by(() => {
    if (!c?.started || c.finished || c.seconds_left === null || c.seconds_left === undefined) return null;
    let t = c.later_seconds || 0;
    for (const d of c.drives) t += driveSeconds(d) || 0;
    const live = copyingFrom?.progress?.eta_seconds;
    if (live != null && !c.drives.some((d) => d.volume_id === copyingFrom.volume_id)) t += live;
    return t;
  });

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
  // While copying runs, the totals are fetched every few seconds.
  $effect(() => {
    if (!c?.running) return;
    const t = setInterval(async () => {
      try {
        const st = await api.get('/api/copy');
        if (o) o = { ...o, copy: st };
      } catch {
        /* the next tick tries again */
      }
    }, 4000);
    return () => clearInterval(t);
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
      'Approving copies nothing by itself: you start copying afterwards.';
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
  function diskName(no, label) {
    const many = (c?.disks_total || s?.disks?.length || 1) > 1;
    if (!label) return `archive disk ${no}`;
    return many ? `archive disk ${no} “${label}”` : `“${label}”`;
  }
  function partText(p) {
    if (!p.top) return 'Files at the top';
    let span = '';
    if (!p.whole && p.first) span = p.first === p.last ? ` ${p.first}` : ` ${p.first} … ${p.last}`;
    return `${p.top}/${span}${p.whole ? ' (all of it)' : ''}`;
  }
  async function startCopying() {
    const n = c.disks_total || 1;
    const onto = n > 1 ? `your ${n} archive disks, one disk at a time and` : `“${o.destination?.label || 'the archive disk'}”,`;
    const text =
      `Start copying? This switches dry run off.\n\n` +
      `${count(c.left_files)} files (${bytes(c.left_bytes)}) will be copied onto ${onto} drive by drive. ` +
      'Each copy is read back from the archive disk and checked before it counts. ' +
      'Your source drives are only read, never written to.\n\nYou can pause at any time.';
    if (!confirm(text)) return;
    await copyCall('start', 'Copying started. Dry run is off.');
  }
  async function copyCall(what, done) {
    busy = true;
    try {
      const st = await api.post(`/api/copy/${what}`);
      o = { ...o, copy: st, dry_run: st.dry_run };
      toast(done, 'good');
    } catch (e) {
      toast(e.message, 'bad');
    } finally {
      busy = false;
      load();
    }
  }
  async function loadProblems(offset = 0) {
    try {
      const r = await api.get(`/api/copy/problems?offset=${offset}`);
      problems = offset && problems ? { ...r, items: [...problems.items, ...r.items] } : r;
    } catch (e) {
      toast(e.message, 'bad');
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
      press Start copying. The plan follows your decisions: it's made again by itself when scans or decisions change.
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
      {#if compared}
        <p class="small">
          Compared with the plan you approved {datetime(o.approved.approved_at)}:
          {#if changeTotal}
            {count(plan.changes.added)} new, {count(plan.changes.moved)} moved, {count(plan.changes.removed)} no longer in it.
            <button class="linkish" onclick={() => pick('changes')}>See the changes</button>
          {:else}no changes.{/if}
        </p>
      {/if}
    </section>

    {#if c && tab === 'browse' && !path}{@render copyCard()}{/if}
    {#if s.disks?.length && tab === 'browse' && !path && !c?.finished}{@render disksCard()}{/if}

    {#if tab === 'browse' && !path && plan.preflight.length && !c?.started}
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
      {#if s.tagged_songs}
        <p class="tiny">{plural(s.tagged_songs, 'song gets', 'songs get')} the tags {s.tagged_songs === 1 ? 'it' : 'they'} lacked written into the archived copy (<a href="/settings">Settings → Music</a>). The originals aren't touched.</p>
      {/if}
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

{#snippet copyCard()}
  {@const prog = running?.progress || {}}
  {@const pct = c.files ? Math.min(100, (100 * doneFiles) / c.files) : 0}
  <section class="card stack copy" class:attention={c.paused || c.waiting_for_destination}>
    <div class="row between">
      <h2>{c.finished ? 'The archive is complete' : c.started ? 'Copying' : 'Copy and check'}</h2>
      {#if c.finished}<span class="badge good">Done {datetime(c.finished_at)}</span>
      {:else if c.running}<span class="badge info">Running</span>
      {:else if c.paused}<span class="badge warn">Paused</span>
      {:else if c.started}<span class="badge neutral">Waiting</span>
      {/if}
    </div>
    {#if o.approved}<p class="tiny muted">For the plan approved {datetime(o.approved.approved_at)}.</p>{/if}

    {#if !c.started}
      <p class="small">
        Copies <strong class="num">{count(c.left_files)}</strong> files ({bytes(c.left_bytes)}) onto
        {#if (c.disks_total || 1) > 1}your <strong>{c.disks_total} archive disks</strong>, filling one disk before the
          next,{:else}<strong>{o.destination?.label || 'the archive disk'}</strong>,{/if} one drive at a time. Every copy is
        read back from the archive disk and checked against its hash before it counts; your drives are only read. Dry run
        is {o.dry_run ? 'on: starting switches it off.' : 'off.'}
      </p>
      {#if c.why_not}<p class="note warn small">{c.why_not}</p>{/if}
      <div class="row">
        <button class="btn primary" disabled={busy || !c.can_start} onclick={startCopying}>Start copying</button>
      </div>
    {:else}
      <div class="stack" style="gap:4px">
        <div class="bar" role="progressbar" aria-valuenow={Math.round(pct)} aria-valuemin="0" aria-valuemax="100"
          aria-label="Files copied"><span style="width:{pct}%"></span></div>
        <p class="small num">
          {count(doneFiles)} of {count(c.files)} files · {bytes(c.done_bytes)} of {bytes(c.bytes)}
          {#if c.already}<span class="muted"> (including {count(c.already)} already in the archive)</span>{/if}
        </p>
        {#if secondsLeft}
          <p class="small">
            <strong>{capital(duration(secondsLeft))}</strong> of copying left{(c.drives.length > 1 || c.later_seconds) ? ', plus the time it takes you to swap drives' : ''}.
          </p>
        {/if}
        {#if c.failed_files || c.quarantined_files}
          <p class="small">
            {#if c.quarantined_files}<span class="badge bad">{plural(c.quarantined_files, 'file')} to quarantine</span>{/if}
            {#if c.failed_files}<span class="badge warn">{plural(c.failed_files, 'file')} couldn't be copied</span>{/if}
          </p>
        {/if}
      </div>

      {#if running}
        <p class="small">
          {#if running.kind === 'finish'}
            Writing the README, manifest and report{#if prog.disk} on <strong>{prog.disk}</strong>{/if}…
          {:else}
            {#if (c.disks_total || 1) > 1 && c.disk}Filling <strong>{diskName(c.disk.no, c.disk.label)}</strong>.{/if}
            {#if prog.phase === 'Getting ready'}
              Getting ready to copy from <strong>{running.label}</strong>: working out which files it gives. With a
              large plan this can take a few minutes.
            {:else}
            From <strong>{running.label}</strong>: {count(prog.files_done || 0)} of {count(prog.files_total || 0)} files
            {#if prog.bytes_total}<span class="num"> · {bytes(prog.bytes_done || 0)} of {bytes(prog.bytes_total)}</span>{/if}
            {#if prog.mbps}<span class="muted num"> · {prog.mbps} MB/s</span>{/if}
            {#if prog.phase === 'Checking copies'}<span class="muted"> · reading back the files just written to check them</span>{/if}
            {/if}
          {/if}
        </p>
        {#if running.kind === 'copy' && prog.bytes_total}
          {@const dpct = Math.min(100, (100 * (prog.bytes_done || 0)) / prog.bytes_total)}
          <div class="bar thin" role="progressbar" aria-valuenow={Math.round(dpct)} aria-valuemin="0" aria-valuemax="100"
            aria-label="Copied from {running.label}"><span style="width:{dpct}%"></span></div>
          {#if prog.eta_seconds != null}
            <p class="small">
              {capital(duration(prog.eta_seconds))} left on this drive.
              {c.drives.some((d) => d.volume_id !== running.volume_id) ? 'Time to swap drives' : 'Done'} around
              <strong>{around(prog.eta_seconds)}</strong>.
            </p>
          {/if}
        {/if}
        {#if running.kind === 'copy' && prog.current}<p class="tiny muted wrap">{prog.current}</p>{/if}
      {/if}

      {#if c.waiting_for_destination && c.disk && !c.disk.registered}
        <p class="note warn small">
          {#if c.disk.no > 1}Archive disk {c.disk.no - 1} is done. The rest goes on archive disk {c.disk.no}:{/if}
          plug in a blank disk and choose <strong>Use for the archive</strong> on the <a href="/drives">Drives</a> page.
          Copying goes on by itself once it's ready.
        </p>
      {:else if c.waiting_for_destination}
        <p class="note warn small">
          Plug in <strong>{c.disk ? diskName(c.disk.no, c.disk.label) : o.destination?.label}</strong>. Copying goes on by
          itself; nothing half-written counts as copied.
        </p>
      {:else if c.paused && o.dry_run}
        <p class="note warn small">Dry run is back on, so copying is paused. Press Start copying to go on where it stopped.</p>
      {:else if c.paused && c.paused_text}
        <p class="note warn small">{c.paused_text}</p>
      {:else if c.paused}
        <p class="note info small">Paused. Resume whenever you like: copying goes on where it stopped.</p>
      {/if}

      {#if !c.finished && c.drives.length}
        <div class="stack" style="gap:6px">
          <h3 class="small">Drives still needed, in this order</h3>
          <ol class="drives">
            {#each c.drives as d, i (d.volume_id)}
              <li class:next={i === 0 && !d.connected && !c.running}>
                <span class="grow wrap"><strong>{d.label}</strong>
                  <span class="tiny muted num">{plural(d.files, 'file')} · {bytes(d.bytes)}{driveSeconds(d)
                    ? ` · ${duration(driveSeconds(d))}${copyingFrom?.volume_id === d.volume_id ? ' left' : ''}` : ''}</span>
                  {#if d.health === 'at_risk' || d.health === 'caution'}<span class="tiny muted">· left for last: its health is doubtful</span>{/if}
                </span>
                {#if copyingFrom?.volume_id === d.volume_id}<span class="badge info">Copying</span>
                {:else if d.connected}<span class="badge good">Connected</span>
                {:else if i === 0 && !c.running}<span class="badge warn">Connect it now</span>
                {:else}<span class="badge neutral">Not connected</span>{/if}
              </li>
            {/each}
          </ol>
          <p class="tiny muted">
            You can plug drives in and out as you go: each drive's copying starts by itself when it's connected, and
            you get a notification when it's time to swap.
          </p>
        </div>
      {/if}

      {#if c.finished}
        <p class="small">
          The archive's own files are on {(c.disks_total || 1) > 1 ? 'every archive disk' : 'the archive disk'}:
          <code>README.txt</code>, and in <code>_Archivist</code> the report, the manifest of every file with its BLAKE3
          hash{(c.disks_total || 1) > 1 ? ' and the disk it is on' : ''}, and a list of every file on every drive and what
          became of it. You can unplug every drive.
        </p>
        <p class="small">
          Checking the archive, repairs and the second copy are on the <a href="/archive">Archive</a> page.
        </p>
      {/if}

      <div class="row">
        {#if c.running || (!c.paused && !c.finished && c.jobs)}
          <button class="btn" disabled={busy} onclick={() => copyCall('pause', 'Pausing: the file being copied finishes first.')}>Pause</button>
        {:else if c.paused && o.dry_run}
          <button class="btn primary" disabled={busy || !c.can_start} onclick={startCopying}>Start copying</button>
        {:else if c.paused}
          <button class="btn primary" disabled={busy} onclick={() => copyCall('resume', 'Copying goes on.')}>Resume</button>
        {/if}
      </div>

      {#if c.failed_files || c.quarantined_files}
        <details ontoggle={(e) => e.currentTarget.open && !problems && loadProblems()}>
          <summary class="small">Files that need a look ({count(c.failed_files + c.quarantined_files)})</summary>
          {#if problems}
            <ul class="files">
              {#each problems.items as it (it.id)}
                <li class="file">
                  <span class="grow">
                    <span class="line"><strong class="wrap">{it.path}</strong><span class="tiny muted num nowrap">{bytes(it.size)}</span></span>
                    <span class="tiny muted wrap">From {it.from_drive} · {it.from_path}</span>
                    <span class="tiny wrap">{it.error}</span>
                    <span class="row" style="gap:4px">
                      {#if it.state === 'quarantined'}<span class="badge bad">In _Quarantine</span>
                      {:else}<span class="badge warn">Not copied</span>{/if}
                    </span>
                  </span>
                </li>
              {/each}
            </ul>
            {#if problems.items.length < problems.total}
              <button class="btn small" onclick={() => loadProblems(problems.items.length)}>Show more</button>
            {/if}
          {:else}<p class="tiny muted">Loading…</p>{/if}
        </details>
      {/if}
    {/if}
  </section>
{/snippet}

{#snippet disksCard()}
  {@const many = s.disks.length > 1}
  {@const missing = s.disks.filter((d) => !d.registered).length}
  <section class="card stack disks" style="gap:10px">
    <div class="stack" style="gap:4px">
      <h2>{many ? `${s.disks.length} archive disks` : 'The archive disk'}</h2>
      <p class="small muted">
        {#if many}
          The archive is split across disks, filled in this order: music first, then photos, then everything else.
          Folders stay together where they fit; the folders continue from one disk to the next, so nothing clashes.
        {:else if s.disks[0].registered}
          It all fits on {diskName(1, s.disks[0].label)}.
        {:else}
          It all fits on one disk.
        {/if}
        {#if missing}
          {missing === 1 ? 'One disk isn’t' : `${missing} disks aren’t`} registered yet: any blank disk of about
          {bytes(o.new_disk_bytes)} will do, registered on the Drives page whenever you like, even once copying has
          started.
        {/if}
      </p>
    </div>
    <ol class="disklist">
      {#each s.disks as d (d.no)}
        {@const pct = d.new_files ? Math.min(100, (100 * d.done_files) / d.new_files) : 0}
        <li>
          <div class="row between">
            <span class="wrap">
              <strong>Disk {d.no}</strong>
              {#if d.label}<span class="small"> “{d.label}”</span>{:else}<span class="small muted"> · any blank disk</span>{/if}
            </span>
            {#if !d.registered}<span class="badge neutral">Not registered</span>
            {:else if d.connected}<span class="badge good">Connected</span>
            {:else}<span class="badge neutral">Not connected</span>{/if}
          </div>
          <span class="tiny muted num">
            {plural(d.files, 'file')} · {bytes(d.bytes)}{#if d.new_files !== d.files} · {count(d.new_files)} new{/if}
          </span>
          {#if c?.started && d.new_files}
            <div class="bar thin" role="progressbar" aria-valuenow={Math.round(pct)} aria-valuemin="0" aria-valuemax="100"
              aria-label="Copied to disk {d.no}"><span style="width:{pct}%"></span></div>
          {/if}
          {#if d.parts?.length}
            <ul class="parts">
              {#each d.parts as p (p.top)}
                <li class="tiny"><span class="wrap">{partText(p)}</span><span class="muted num nowrap">{bytes(p.bytes)}</span></li>
              {/each}
            </ul>
          {/if}
        </li>
      {/each}
    </ol>
    {#if s.too_big}
      <p class="note warn small">
        {plural(s.too_big, 'file')} ({bytes(s.too_big_bytes)}) {s.too_big === 1 ? 'is' : 'are'} bigger than an archive
        disk can hold, so {s.too_big === 1 ? 'it isn’t' : 'they aren’t'} copied. The report lists them.
      </p>
    {/if}
    <p class="tiny muted">
      Each disk gets its own README saying what's on it and on the others, and the manifest of the whole archive.
      A disk can turn out to hold a little less than planned; then the rest simply goes on the next one.
    </p>
  </section>
{/snippet}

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
  .disklist {
    list-style: none;
    margin: 0;
    padding: 0;
    display: grid;
    gap: 10px;
  }
  .disklist > li {
    display: grid;
    gap: 4px;
    padding: 10px 12px;
    border: 1px solid var(--border);
    border-radius: 10px;
  }
  .parts {
    list-style: none;
    margin: 0;
    padding: 0;
    display: grid;
    gap: 2px;
  }
  .parts li {
    display: flex;
    justify-content: space-between;
    gap: 10px;
  }
  .disks .bar.thin {
    height: 6px;
    border-radius: 999px;
    background: var(--surface-2);
    overflow: hidden;
  }
  .disks .bar.thin span {
    display: block;
    height: 100%;
    background: var(--accent);
  }
  .copy .bar {
    height: 10px;
    border-radius: 999px;
    background: var(--surface-2);
    overflow: hidden;
  }
  .copy .bar span {
    display: block;
    height: 100%;
    background: var(--accent);
    transition: width 0.4s;
  }
  .copy .bar.thin {
    height: 6px;
  }
  .between {
    justify-content: space-between;
    align-items: center;
  }
  .block {
    display: block;
  }
  .drives {
    list-style: none;
    margin: 0;
    padding: 0;
    display: flex;
    flex-direction: column;
  }
  .drives li {
    display: flex;
    gap: 10px;
    align-items: center;
    padding: 8px 0;
  }
  .drives li + li {
    border-top: 1px solid var(--border);
  }
  .drives li.next strong {
    color: var(--warn);
  }
  .drives .grow {
    display: flex;
    flex-direction: column;
    gap: 1px;
  }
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
