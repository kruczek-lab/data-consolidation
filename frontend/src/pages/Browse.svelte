<script>
  import { api, route } from '../lib/state.svelte.js';
  import { bytes, count, mtime } from '../lib/format.js';
  import FileSheet from '../lib/components/FileSheet.svelte';
  import Thumb from '../lib/components/Thumb.svelte';
  import GradeBadge from '../lib/components/GradeBadge.svelte';

  let detail = $state(null);

  let b = $state(null);
  let err = $state('');
  let extra = $state([]);

  const params = $derived(new URLSearchParams(route.search));
  const volume = $derived(params.get('volume'));
  const dir = $derived(params.get('dir'));

  async function load(offset = 0) {
    if (!volume) return;
    try {
      const p = new URLSearchParams({ volume_id: volume, offset: String(offset), limit: '500' });
      if (dir) p.set('dir_id', dir);
      const r = await api.get(`/api/browse?${p}`);
      if (offset === 0) {
        b = r;
        extra = [];
      } else {
        extra = [...extra, ...r.files];
      }
      err = '';
    } catch (e) {
      err = e.message;
    }
  }
  $effect(() => {
    volume;
    dir;
    load(0);
  });
  const files = $derived(b ? [...b.files, ...extra] : []);
  const DUP = { identical: 'identical', renamed: 'same files, some renamed or moved', near: 'nearly identical',
    contained: 'one copy has everything the others have' };
</script>

<main class="page">
  {#if !volume}
    <p>Choose a drive under <a href="/drives">Drives</a> to browse it.</p>
  {/if}
  {#if err}<p class="note bad">{err}</p>{/if}
  {#if b}
    <p class="small"><a href="/drives/{b.volume.id}">← {b.volume.label}</a></p>
    <nav aria-label="Folder path" class="crumbs small">
      {#each b.breadcrumbs as c, i}
        {#if i > 0}<span class="muted"> / </span>{/if}
        {#if i < b.breadcrumbs.length - 1}<a href="/browse?volume={volume}&dir={c.id}">{i === 0 ? b.volume.label : c.name}</a>
        {:else}<strong>{i === 0 ? b.volume.label : c.name}</strong>{/if}
      {/each}
    </nav>
    <p class="muted small">
      {count(b.dir.n_files)} files, {bytes(b.dir.n_bytes)} in this folder and below
      {#if b.dir.scan_state === 'trash' || b.dir.scan_state === 'junk'} · not opened: it's a {b.dir.scan_state} folder{/if}
    </p>
    {#if b.dir.duplicate}
      <p class="note info small">
        This folder is also somewhere else ({DUP[b.dir.duplicate.label] || 'a copy'}, {b.dir.duplicate.others === 1 ? '1 other place' : `${b.dir.duplicate.others} other places`}).
        <a href="/duplicates/folders/{b.dir.duplicate.group_id}">Compare the copies</a>
      </p>
    {/if}

    {#if b.folders.length}
      <section class="card stack">
        <div class="table-box">
          <table>
            <thead><tr><th>Folder</th><th>Files</th><th style="text-align:right">Size</th></tr></thead>
            <tbody>
              {#each b.folders as f (f.id)}
                <tr>
                  <td class="wrap">
                    <a href="/browse?volume={volume}&dir={f.id}">{f.name}</a>
                    {#if f.scan_state === 'trash'}<span class="badge neutral">trash, not opened</span>
                    {:else if f.scan_state === 'junk'}<span class="badge neutral">system clutter, not opened</span>
                    {:else if f.scan_state === 'error'}<span class="badge bad">couldn't be listed</span>{/if}
                    {#if f.duplicate}<a class="badge info" href="/duplicates/folders/{f.duplicate.group_id}" title="Compare the copies">also elsewhere</a>{/if}
                    {#if f.flag_labels.length && f.scan_state === 'done'}<br /><span class="tiny muted">{f.flag_labels.join(', ')}</span>{/if}
                  </td>
                  <td class="num muted">{f.n_files !== null ? count(f.n_files) : ''}</td>
                  <td class="num nowrap" style="text-align:right">{f.n_bytes !== null ? bytes(f.n_bytes) : ''}</td>
                </tr>
              {/each}
            </tbody>
          </table>
        </div>
      </section>
    {/if}

    {#if files.length}
      <section class="card stack">
        <div class="table-box">
          <table>
            <thead><tr><th>File</th><th>Copies</th><th>Modified</th><th style="text-align:right">Size</th></tr></thead>
            <tbody>
              {#each files as f (f.id)}
                <tr>
                  <td class="wrap">
                    <div class="fileline">
                      <Thumb hex={f.hex} has={f.thumb} kind={f.kind} grade={f.health} size={40} />
                      <div>
                        <button class="linklike" onclick={() => (detail = f.id)}>{f.name}</button>
                        {#if f.flag_labels.length}<br /><span class="tiny muted">{f.flag_labels.join(', ')}</span>{/if}
                        {#if f.hash_state === 'error'}<br /><span class="tiny" style="color:var(--bad)">Couldn't be read: {f.read_error}</span>{/if}
                        {#if f.health === 'corrupt' || f.health === 'suspect'}<br /><GradeBadge grade={f.health} title={f.health_why || ''} />{/if}
                      </div>
                    </div>
                  </td>
                  <td class="nowrap">
                    {#if f.other_drives > 0}<span class="badge info">{f.other_drives} other drive{f.other_drives > 1 ? 's' : ''}</span>
                    {:else if f.hash_state === 'full'}<span class="badge warn">only here</span>
                    {:else if f.hash_state === 'none' || f.hash_state === 'partial'}<span class="tiny muted">not fingerprinted yet</span>{/if}
                  </td>
                  <td class="nowrap muted small">{mtime(f.mtime_ns)}</td>
                  <td class="num nowrap" style="text-align:right">{bytes(f.size)}</td>
                </tr>
              {/each}
            </tbody>
          </table>
        </div>
        {#if files.length < b.total_files}
          <button class="btn" onclick={() => load(files.length)}>Show more ({count(b.total_files - files.length)} left)</button>
        {/if}
      </section>
    {/if}
    {#if !b.folders.length && !files.length}<p class="muted">This folder is empty.</p>{/if}
  {/if}
  {#if detail}
    <FileSheet fileId={detail} onclose={() => (detail = null)} />
  {/if}
</main>

<style>
  .crumbs {
    display: flex;
    flex-wrap: wrap;
    gap: 2px;
  }
  .fileline {
    display: flex;
    gap: 10px;
    align-items: flex-start;
  }
  .linklike {
    background: none;
    border: none;
    padding: 0;
    font: inherit;
    color: var(--accent);
    cursor: pointer;
    text-align: left;
    min-height: 32px;
  }
</style>
