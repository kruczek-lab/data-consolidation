<script>
  import { untrack } from 'svelte';
  import { api, query, setQuery, route, live, toast } from '../lib/state.svelte.js';
  import { bytes, count, plural, seconds, previewUrl } from '../lib/format.js';
  import Thumb from '../lib/components/Thumb.svelte';
  import GradeBadge from '../lib/components/GradeBadge.svelte';

  const TABS = [
    ['library', 'Library'],
    ['unsorted', 'Unsorted'],
    ['playlists', 'Playlists'],
    ['player', 'Not archived'],
  ];
  const ENTRY = {
    found: ['✓', 'good', 'Found'],
    ambiguous: ['?', 'warn', 'Several files match; the closest is used'],
    missing: ['✕', 'bad', 'Not found on any drive scanned so far'],
    stream: ['↗', 'neutral', 'An internet address, kept as it is'],
    left_out: ['!', 'warn', 'Found, but damaged: left out of the playlist'],
  };

  let tab = $state(query().get('tab') || 'library');
  let sum = $state(null);
  let folder = $state(null);
  let lists = $state(null);
  let open = $state(null);
  let player = $state(null);
  let err = $state('');
  let q = $state('');
  let found = $state(null);
  let searchTimer;

  const path = $derived(new URLSearchParams(route.search).get('path') || (tab === 'unsorted' ? '_Unsorted' : ''));
  const listId = $derived(Number(new URLSearchParams(route.search).get('playlist')) || null);

  async function loadSummary() {
    try {
      sum = await api.get('/api/music');
      err = '';
    } catch (e) {
      err = e.message;
    }
  }
  async function loadFolder(p) {
    try {
      folder = await api.get(`/api/music/browse?path=${encodeURIComponent(p)}`);
    } catch (e) {
      err = e.message;
    }
  }
  async function loadLists() {
    try {
      lists = await api.get('/api/music/playlists');
    } catch (e) {
      err = e.message;
    }
  }
  async function openList(id) {
    if (!id) {
      open = null;
      return;
    }
    try {
      open = await api.get(`/api/music/playlists/${id}`);
    } catch (e) {
      open = null;
      toast(e.message, 'bad');
    }
  }
  async function loadPlayer() {
    try {
      player = await api.get('/api/music/player-files');
    } catch (e) {
      err = e.message;
    }
  }

  // Reload when a job finishes: a scan, the duplicate search, or deciding again all change the layout.
  let lastJobs = null;
  $effect(() => {
    const now = live.jobs.map((j) => `${j.id}:${j.state}`).join(',');
    untrack(() => {
      if (now !== lastJobs) {
        loadSummary();
        if (lastJobs !== null) refresh();
      }
      lastJobs = now;
    });
  });
  function refresh() {
    if (tab === 'library' || tab === 'unsorted') loadFolder(path);
    else if (tab === 'playlists') {
      loadLists();
      openList(listId);
    } else loadPlayer();
  }
  $effect(() => {
    const t = tab;
    const p = path;
    const l = listId;
    untrack(() => {
      if (t === 'library' || t === 'unsorted') loadFolder(p);
      else if (t === 'playlists') {
        if (!lists) loadLists();
        openList(l);
      } else loadPlayer();
    });
  });

  function pick(id) {
    tab = id;
    q = '';
    found = null;
    setQuery({ tab: id === 'library' ? null : id, path: null, playlist: null });
  }
  function folderHref(p) {
    const params = new URLSearchParams();
    if (tab !== 'library') params.set('tab', tab);
    if (p && !(tab === 'unsorted' && p === '_Unsorted')) params.set('path', p);
    const s = params.toString();
    return '/music' + (s ? `?${s}` : '');
  }
  function onSearch() {
    clearTimeout(searchTimer);
    searchTimer = setTimeout(async () => {
      if (q.trim().length < 2) {
        found = null;
        return;
      }
      try {
        found = await api.get(`/api/music/search?q=${encodeURIComponent(q.trim())}`);
      } catch (e) {
        toast(e.message, 'bad');
      }
    }, 250);
  }

  const s = $derived(sum?.summary);
  const tiles = $derived(
    s
      ? {
          library: [count(s.songs - s.unsorted), s.songs - s.unsorted === 1 ? 'song filed by artist and album' : 'songs filed by artist and album'],
          unsorted: [count(s.unsorted), s.unsorted === 1 ? 'song without enough tags' : 'songs without enough tags'],
          playlists: [count(sum.playlists.written), sum.playlists.written === 1 ? 'playlist rebuilt' : 'playlists rebuilt'],
          player: [count(sum.player_files.count), sum.player_files.kept ? 'old player files, archived as they are' : 'old player files left behind'],
        }
      : null,
  );
  const crumbs = $derived(folder ? folder.crumbs.filter((c) => !(tab === 'unsorted' && c.path === '_Unsorted')) : []);
  const albumTime = (sec) => (sec >= 3600 ? `${Math.floor(sec / 3600)} h ${Math.round((sec % 3600) / 60)} min` : `${Math.round(sec / 60)} min`);
</script>

<main class="page">
  <div class="stack" style="gap:6px">
    <h1>Music</h1>
    <p class="muted small">
      The Music folder of the archive, as it will be: every song kept once, filed by artist and album, with your playlists
      rebuilt to point at the songs that are kept. Nothing is copied yet. This follows your decisions and changes with them.
    </p>
    {#if sum?.line}<p><strong>{sum.line}</strong></p>{/if}
  </div>
  {#if err}<p class="note bad">{err}</p>{/if}
  {#if sum && !sum.analyzed && s?.songs}
    <p class="note">
      Archivist is looking through your drives again (see <a href="/jobs">Jobs</a>). Playlists are read and songs
      refiled when it ends: reload this page then.
    </p>
  {/if}

  {#if sum && !s?.songs}
    <p class="card muted">
      {sum.analyzed
        ? 'No music found yet. Songs are recognised by their tags, or by being in a music folder (Music, My Music, iTunes).'
        : "Nothing filed yet. Music is filed once a drive has been scanned and duplicates have been looked for."}
    </p>
  {:else if tiles}
    <div class="tiles" role="tablist" aria-label="Music">
      {#each TABS as [id, name]}
        <button class="tile" role="tab" aria-selected={tab === id} onclick={() => pick(id)}>
          <span class="small">{name}</span>
          <span class="big num">{tiles[id][0]}</span>
          <span class="tiny">{tiles[id][1]}</span>
        </button>
      {/each}
    </div>

    {#if tab === 'library' || tab === 'unsorted'}
      {#if tab === 'unsorted'}
        <p class="small muted">
          Songs whose tags don't say enough to file them: no artist, or neither a title nor an album. They're never
          guessed. Each keeps its own name, in the folder it came from, under <code>Music/_Unsorted/</code> and the drive's
          name. Tagging them later (with a tool like Mp3tag or beets) lets you file them yourself.
        </p>
      {:else}
        <label class="search">
          <span class="sr-only">Search songs</span>
          <input type="search" placeholder="Search by title, artist, album or file name" bind:value={q} oninput={onSearch} />
        </label>
      {/if}

      {#if found}
        <section class="card stack">
          <h2 class="small">{found.songs.length ? `${plural(found.songs.length, 'song')} found${found.songs.length >= 100 ? ' (the first 100)' : ''}` : 'Nothing found'}</h2>
          {#each found.folders as f}
            <a class="small" href={folderHref(f.path)} onclick={() => { q = ''; found = null; }}>Music/{f.path}/ <span class="muted">({plural(f.songs, 'song')})</span></a>
          {/each}
          <ul class="songs">
            {#each found.songs as song (song.content_id)}
              {@render songRow(song, true)}
            {/each}
          </ul>
        </section>
      {:else if folder}
        <nav class="crumbs small" aria-label="Folder">
          <a href={folderHref(tab === 'unsorted' ? '_Unsorted' : '')}>Music{tab === 'unsorted' ? '/_Unsorted' : ''}</a>
          {#each crumbs as c}
            <span aria-hidden="true">/</span><a href={folderHref(c.path)} aria-current={c.path === folder.path ? 'page' : undefined}>{c.name}</a>
          {/each}
        </nav>

        {#if folder.album}
          {@const a = folder.album}
          <section class="card album">
            <Thumb hex={folder.cover} has={!!folder.cover} kind="audio" size={112} alt="Cover" />
            <div class="stack" style="gap:2px;min-width:0">
              <span class="tiny muted">{a.status === 'compilation' ? 'Compilation' : 'Album'}</span>
              <h2 class="wrap">{a.album}</h2>
              {#if a.artist}<p class="wrap">{a.artist}</p>{/if}
              <p class="small muted num">
                {[a.year, plural(a.songs, 'song'), a.discs > 1 ? `${a.discs} discs` : null, a.seconds ? albumTime(a.seconds) : null, bytes(a.bytes)].filter(Boolean).join(' · ')}
              </p>
              <p class="tiny muted">From {a.sources.join(', ')}</p>
            </div>
          </section>
        {/if}

        {#if folder.folders.length}
          <ul class="folders card">
            {#each folder.folders as f (f.path)}
              <li>
                <a href={folderHref(f.path)}>
                  <Thumb hex={f.cover} has={!!f.cover} kind="audio" size={44} />
                  <span class="grow wrap">
                    <strong>{f.name}</strong>
                    <span class="tiny muted num">
                      {[plural(f.songs, 'song') + (f.folders ? ` in ${plural(f.folders, 'folder')}` : ''), bytes(f.bytes)].join(' · ')}
                    </span>
                  </span>
                  {#if f.status === 'unsorted'}<span class="badge warn">Unsorted</span>{:else if f.status === 'compilation'}<span class="badge neutral">Compilations</span>{/if}
                  <span class="chev" aria-hidden="true">›</span>
                </a>
              </li>
            {/each}
          </ul>
        {/if}

        {#if folder.songs.length}
          <section class="card stack" style="gap:6px">
            <ul class="songs">
              {#each folder.songs as song (song.content_id)}
                {@render songRow(song, false)}
              {/each}
            </ul>
            {#if folder.extras.length}
              <div class="extras">
                <p class="tiny"><strong>Also in this folder</strong></p>
                {#each folder.extras as x}
                  <p class="tiny muted wrap">
                    {x.name} · {x.role === 'cover' ? `cover picture${x.note ? `, ${x.note}` : ''}` : 'cue sheet'} · from {x.before.drive} · {x.before.path}
                  </p>
                {/each}
              </div>
            {/if}
          </section>
        {:else if !folder.folders.length}
          <p class="card muted">{folder.path ? 'This folder is empty now. Its songs may have been left out by a decision, or filed elsewhere.' : 'No songs here.'}</p>
        {/if}
      {:else}
        <p class="muted">Loading…</p>
      {/if}
    {:else if tab === 'playlists'}
      <p class="small muted">
        Your playlists, rebuilt to point at the songs that are kept: if a playlist named an MP3 that's left out for a
        FLAC of the same song, it plays the FLAC. They'll be written to <code>Music/_Playlists/</code> as <code>.m3u8</code>
        files, which almost every player opens. The original playlist files are archived too, unchanged.
      </p>
      {#if open}
        <section class="card stack">
          <div class="row between" style="align-items:flex-start">
            <div class="stack" style="gap:2px">
              <a class="small" href="/music?tab=playlists">‹ All playlists</a>
              <h2 class="wrap">{open.name}</h2>
              <p class="small muted wrap">
                {open.format_words}{open.smart ? ' (smart playlist, as it was when iTunes last saved it)' : ''}
                {#if open.source} · {open.source.drive} · {open.source.path}{/if}
              </p>
              {#if open.out_name}<p class="small">Written as <code>Music/_Playlists/{open.out_name}</code></p>{/if}
              {#if open.same_as}<p class="small muted">The same songs as “{open.same_as_name}”, so it's written once.</p>{/if}
            </div>
            <span class="small num">
              {open.found + open.ambiguous} of {open.entries} found{#if open.left_out}<br /><span class="warn-text">{open.left_out} damaged</span>{/if}
            </span>
          </div>
          <ol class="entries">
            {#each open.lines as e (e.pos)}
              <li>
                <span class="mark {ENTRY[e.status][1]}" title={ENTRY[e.status][2]} aria-label={ENTRY[e.status][2]}>{ENTRY[e.status][0]}</span>
                <span class="grow stack" style="gap:1px;min-width:0">
                  {#if e.hint}<strong class="small wrap">{e.hint}</strong>{/if}
                  {#if e.target}
                    <span class="small wrap">{e.target}</span>
                  {:else if e.status === 'missing'}
                    <span class="small bad-text">Not found on any drive scanned so far</span>
                  {/if}
                  <span class="tiny muted wrap">{e.status === 'stream' ? '' : 'Was '}{e.shown}{e.how && e.how !== 'found where the playlist says' ? ` · ${e.how}` : ''}</span>
                  {#if e.note}<span class="tiny">{e.note}</span>{/if}
                  {#if e.status === 'ambiguous'}<span class="tiny warn-text">Several files match this; the closest one is used.</span>{/if}
                </span>
              </li>
            {/each}
          </ol>
          {#if open.missing}
            <p class="tiny muted">Songs not found are listed in the rebuilt playlist as comments, so nothing is lost. They may be on a drive that hasn't been scanned yet.</p>
          {/if}
        </section>
      {:else if lists}
        {#if !lists.items.length}
          <p class="card muted">No playlists found yet. Playlist files (.m3u, .pls, .wpl, .xspf) and old iTunes libraries are read while drives are scanned.</p>
        {:else}
          <ul class="folders card">
            {#each lists.items as p (p.id)}
              <li>
                {#if p.error}
                  <div class="item">
                    <span class="grow wrap">
                      <strong>{p.name}</strong>
                      <span class="tiny bad-text">Couldn't be read: {p.error}</span>
                      {#if p.source}<span class="tiny muted">{p.source.drive} · {p.source.path}</span>{/if}
                    </span>
                  </div>
                {:else}
                  <a href="/music?tab=playlists&playlist={p.id}">
                    <span class="grow wrap">
                      <strong>{p.name}</strong>
                      <span class="tiny muted">
                        {p.format_words}{p.smart ? ' (smart)' : ''} · {plural(p.entries, 'song')}
                        {#if p.missing}<span class="bad-text"> · {count(p.missing)} not found</span>{/if}
                        {#if p.same_as} · the same as “{p.same_as_name}”{/if}
                      </span>
                      {#if p.source}<span class="tiny muted">{p.source.drive} · {p.source.path}</span>{/if}
                    </span>
                    {#if p.same_as}<span class="badge neutral">Written once</span>{/if}
                    <span class="chev" aria-hidden="true">›</span>
                  </a>
                {/if}
              </li>
            {/each}
          </ul>
        {/if}
        {#if lists.history.top.length}
          <section class="card stack">
            <h2>Play history</h2>
            <p class="small muted">
              Ratings and play counts from {plural(sum.history.libraries, 'old iTunes library', 'old iTunes libraries')}, for
              {plural(sum.history.songs, 'song')}. They'll be saved in <code>Music/_Playlists/library-history.csv</code>, which
              any spreadsheet opens. A song in two libraries counts once, with its highest numbers.
            </p>
            <div class="table-box">
              <table>
                <thead><tr><th>Most played</th><th class="num">Plays</th><th>Rating</th></tr></thead>
                <tbody>
                  {#each lists.history.top as h (h.key)}
                    <tr>
                      <td class="wrap"><strong>{h.name || '?'}</strong>{h.artist ? ` · ${h.artist}` : ''}<br />{#if h.found}<span class="tiny muted">{h.target || ''}</span>{:else}<span class="tiny bad-text">Not found on any drive scanned so far</span>{/if}</td>
                      <td class="num">{count(h.plays || 0)}</td>
                      {#if h.stars}
                        <td class="nowrap" aria-label="{h.stars} of 5 stars">{'★'.repeat(h.stars)}<span class="muted">{'☆'.repeat(5 - h.stars)}</span></td>
                      {:else}
                        <td class="nowrap muted small">not rated</td>
                      {/if}
                    </tr>
                  {/each}
                </tbody>
              </table>
            </div>
          </section>
        {/if}
      {:else}
        <p class="muted">Loading…</p>
      {/if}
    {:else}
      <p class="small muted">
        Files that only meant something to an old music player: iTunes, Windows Media Player and Winamp databases and
        their artwork caches. Your songs, playlists, ratings and play counts have already been read from them.
        {#if player?.kept}You've chosen to archive them anyway, as they are.{:else}They're left out of the archive unless you
          switch on <a href="/settings#music">Keep old player files</a> in Settings.{/if}
      </p>
      {#if player}
        {#if !player.groups.length}
          <p class="card muted">None found.</p>
        {:else}
          <ul class="folders card">
            {#each player.groups as g}
              <li>
                <div class="item">
                  <span class="grow wrap">
                    <strong>{g.what}</strong>
                    <span class="tiny muted num">{plural(g.count, 'file')} · {bytes(g.bytes)}</span>
                    {#each g.examples as x}<span class="tiny muted">{x.drive} · {x.path}</span>{/each}
                  </span>
                </div>
              </li>
            {/each}
          </ul>
        {/if}
      {/if}
    {/if}
  {/if}
</main>

{#snippet songRow(song, showFolder)}
  <li class="song">
    <div class="line">
      <span class="grow wrap">
        <strong>{song.name}</strong>
        {#if song.health === 'corrupt' || song.health === 'suspect'}<GradeBadge grade={song.health} />{/if}
      </span>
      <span class="tiny muted num nowrap">{[song.quality, song.duration_s ? seconds(song.duration_s) : null].filter(Boolean).join(' · ')}</span>
    </div>
    {#if showFolder}<span class="tiny wrap">Music/{song.folder}/</span>{/if}
    <span class="tiny muted wrap">From {song.before.drive} · {song.before.path}</span>
    {#if song.from_version}<span class="tiny wrap">{song.from_version[0].toUpperCase() + song.from_version.slice(1)}</span>{/if}
    {#if song.tags_from || song.note || song.group_id}
      <span class="tiny wrap">
        {[song.tags_from, song.note].filter(Boolean).join('; ')}{#if song.group_id}{song.tags_from || song.note ? ' · ' : ''}<a href="/review?group={song.group_id}">other files of this song</a>{/if}
      </span>
    {/if}
    {#if song.clip}
      <audio controls preload="none" src={previewUrl(song.hex, 'clip')}>Your browser can't play this clip.</audio>
    {/if}
  </li>
{/snippet}

<style>
  .tiles {
    display: grid;
    grid-template-columns: repeat(auto-fit, minmax(160px, 1fr));
    gap: 10px;
  }
  .tile {
    display: flex;
    flex-direction: column;
    align-items: flex-start;
    gap: 2px;
    padding: 12px 16px;
    border-radius: var(--radius);
    border: 1px solid var(--border);
    background: var(--surface);
    color: var(--ink);
    font: inherit;
    text-align: left;
    cursor: pointer;
  }
  .tile .big {
    font-size: 24px;
  }
  .tile[aria-selected='true'] {
    border: 2px solid var(--accent);
    background: var(--accent-bg);
    color: var(--accent-ink);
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
  .album {
    display: flex;
    gap: 16px;
    align-items: flex-start;
  }
  .folders {
    list-style: none;
    margin: 0;
    padding: 4px 0;
  }
  .folders li + li {
    border-top: 1px solid var(--border);
  }
  .folders a,
  .folders .item {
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
  .folders .grow,
  .entries .grow {
    display: flex;
    flex-direction: column;
    gap: 1px;
  }
  .grow {
    flex: 1 1 auto;
    min-width: 0;
  }
  .chev {
    color: var(--muted);
    font-size: 20px;
  }
  .songs {
    list-style: none;
    margin: 0;
    padding: 0;
    display: flex;
    flex-direction: column;
  }
  .song {
    display: flex;
    flex-direction: column;
    gap: 2px;
    padding: 8px 0;
  }
  .song + .song {
    border-top: 1px solid var(--border);
  }
  .song .line {
    display: flex;
    gap: 10px;
    align-items: baseline;
    flex-wrap: wrap;
    justify-content: space-between;
  }
  .song audio {
    height: 32px;
    max-width: 100%;
    margin-top: 4px;
  }
  .extras {
    border-top: 1px solid var(--border);
    padding-top: 8px;
  }
  .entries {
    list-style: none;
    margin: 0;
    padding: 0;
    display: flex;
    flex-direction: column;
    gap: 10px;
  }
  .entries li {
    display: flex;
    gap: 10px;
    align-items: flex-start;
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
  .bad-text {
    color: var(--bad);
  }
  .warn-text {
    color: var(--warn);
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
    .album {
      gap: 12px;
    }
  }
</style>
