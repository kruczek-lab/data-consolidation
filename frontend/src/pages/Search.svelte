<script>
  import { onMount } from 'svelte';
  import { api, query, setQuery } from '../lib/state.svelte.js';
  import { bytes } from '../lib/format.js';
  import FileSheet from '../lib/components/FileSheet.svelte';
  import Thumb from '../lib/components/Thumb.svelte';
  import GradeBadge from '../lib/components/GradeBadge.svelte';

  const q0 = query();
  let q = $state(q0.get('q') || '');
  let type = $state(q0.get('type') || 'all');
  let volume = $state(q0.get('volume') || '');
  let res = $state(null);
  let drives = $state([]);
  let detail = $state(null);
  let err = $state('');
  let timer;

  onMount(async () => {
    try {
      drives = (await api.get('/api/drives')).drives.filter((d) => d.role === 'source');
    } catch {
      drives = [];
    }
    if (q) run();
  });

  async function run() {
    setQuery({ q, type: type === 'all' ? null : type, volume: volume || null });
    if (!q.trim()) {
      res = null;
      return;
    }
    try {
      const p = new URLSearchParams({ q, type, limit: '100' });
      if (volume) p.set('volume_id', volume);
      res = await api.get(`/api/search?${p}`);
      err = '';
    } catch (e) {
      err = e.message;
    }
  }
  function typed() {
    clearTimeout(timer);
    timer = setTimeout(run, 250);
  }
  function open(f) {
    detail = f.id;
  }
</script>

<main class="page">
  <h1>Search the catalog</h1>
  <p class="muted small">
    Find a file or folder by name on every drive, including the ones that aren't plugged in. Pick a file to see every copy.
  </p>
  <form class="stack" onsubmit={(e) => { e.preventDefault(); run(); }}>
    <label class="sr-only" for="q">Search</label>
    <input id="q" type="search" bind:value={q} oninput={typed} placeholder="e.g. Christmas 2009, IMG_0412, Thesis" autocomplete="off" />
    <div class="row">
      <div class="chips" role="group" aria-label="What to find">
        {#each [['all', 'Everything'], ['files', 'Files'], ['folders', 'Folders']] as [id, text]}
          <button type="button" class="chip" aria-pressed={type === id} onclick={() => { type = id; run(); }}>{text}</button>
        {/each}
      </div>
      <select bind:value={volume} onchange={run} aria-label="Drive" style="max-width:280px">
        <option value="">All drives</option>
        {#each drives as d}<option value={String(d.id)}>{d.label}</option>{/each}
      </select>
    </div>
  </form>
  {#if err}<p class="note bad">{err}</p>{/if}

  {#if res}
    {#if res.folders.length}
      <section class="card stack" aria-labelledby="fold-h">
        <h2 id="fold-h">Folders ({res.folders.length}{res.folders.length >= 100 ? '+' : ''})</h2>
        <div class="table-box">
          <table>
            <tbody>
              {#each res.folders as f (f.id)}
                <tr>
                  <td class="wrap"><a href="/browse?volume={f.volume_id}&dir={f.id}">{f.path || '/'}</a>
                    {#if f.flag_labels.length}<br /><span class="tiny muted">{f.flag_labels.join(', ')}</span>{/if}</td>
                  <td class="nowrap">{f.label}</td>
                  <td class="num nowrap" style="text-align:right">{f.n_bytes !== null ? bytes(f.n_bytes) : ''}</td>
                </tr>
              {/each}
            </tbody>
          </table>
        </div>
      </section>
    {/if}
    {#if res.files.length}
      <section class="card stack" aria-labelledby="file-h">
        <h2 id="file-h">Files ({res.files.length}{res.files.length >= 100 ? '+' : ''})</h2>
        <div class="table-box">
          <table>
            <tbody>
              {#each res.files as f (f.id)}
                <tr>
                  <td class="wrap">
                    <div class="fileline">
                      <Thumb hex={f.hex} has={f.thumb} kind={f.kind} grade={f.health} size={44} />
                      <div>
                        <button class="linklike" onclick={() => open(f)}>{f.name}</button><br />
                        <span class="tiny muted">{f.dir_path || '/'}</span>
                        {#if f.flag_labels.length}<br /><span class="tiny muted">{f.flag_labels.join(', ')}</span>{/if}
                        {#if f.health === 'corrupt' || f.health === 'suspect'}<br /><GradeBadge grade={f.health} title={f.health_why || ''} />{/if}
                      </div>
                    </div>
                  </td>
                  <td class="nowrap">{f.label}</td>
                  <td class="nowrap">
                    {#if f.other_drives > 0}<span class="badge info">also on {f.other_drives} other drive{f.other_drives > 1 ? 's' : ''}</span>
                    {:else if f.hash_state === 'full'}<span class="badge warn">only here</span>{/if}
                  </td>
                  <td class="num nowrap" style="text-align:right">{bytes(f.size)}</td>
                </tr>
              {/each}
            </tbody>
          </table>
        </div>
      </section>
    {/if}
    {#if !res.files.length && !res.folders.length}
      <p class="muted">Nothing called “{res.query}” on any scanned drive.</p>
    {/if}
  {/if}

  {#if detail}
    <FileSheet fileId={detail} onclose={() => (detail = null)} />
  {/if}
</main>

<style>
  .linklike {
    background: none;
    border: none;
    padding: 0;
    font: inherit;
    font-weight: 600;
    color: var(--accent);
    cursor: pointer;
    text-align: left;
    min-height: 32px;
  }
  .fileline {
    display: flex;
    gap: 10px;
    align-items: flex-start;
  }
</style>
