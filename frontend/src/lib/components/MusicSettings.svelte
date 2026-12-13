<script>
  // Settings → Music: how songs are filed, with examples of what the templates give.
  import { api, toast } from '../state.svelte.js';

  let { s, onsave } = $props();
  let defaults = $state(null);
  let album = $state('');
  let comp = $state('');
  let preview = $state(null);
  let timer;

  $effect(() => {
    api.get('/api/music').then((m) => {
      defaults = m.default_templates;
      album = m.templates.album;
      comp = m.templates.compilation;
      check();
    }).catch(() => {});
  });

  function check() {
    clearTimeout(timer);
    timer = setTimeout(async () => {
      try {
        preview = await api.post('/api/music/template-preview', { album, compilation: comp });
      } catch (e) {
        preview = null;
      }
    }, 200);
  }
  async function saveTemplates() {
    try {
      await api.patch('/api/settings', { music_templates: { album, compilation: comp } });
      toast('Saved. The Music folder follows the new templates.');
    } catch (e) {
      toast(e.message, 'bad');
    }
  }
  function reset() {
    album = defaults.album;
    comp = defaults.compilation;
    check();
  }
  const changed = $derived(defaults && (album !== defaults.album || comp !== defaults.compilation));
</script>

<p class="small muted">
  How songs are named in the archive's Music folder. Fields in curly brackets come from each song's tags; a part in
  square brackets is left out when a field in it is empty (no year, or a single disc). Songs without enough tags always
  go to <code>_Unsorted</code>, under their own names.
</p>
<label class="stack small" style="gap:4px">
  <span>Albums</span>
  <input type="text" bind:value={album} oninput={check} spellcheck="false" autocomplete="off" />
  {#if preview?.errors?.album}<span class="tiny bad-text">{preview.errors.album}</span>{/if}
</label>
<label class="stack small" style="gap:4px">
  <span>Compilations (albums by various artists)</span>
  <input type="text" bind:value={comp} oninput={check} spellcheck="false" autocomplete="off" />
  {#if preview?.errors?.compilation}<span class="tiny bad-text">{preview.errors.compilation}</span>{/if}
</label>
<p class="tiny muted">
  Fields: <code>{'{albumartist}'}</code> <code>{'{artist}'}</code> <code>{'{album}'}</code> <code>{'{year}'}</code>
  <code>{'{disc}'}</code> <code>{'{track:02}'}</code> (two digits) <code>{'{title}'}</code> <code>{'{genre}'}</code>
</p>
{#if preview?.examples?.length}
  <div class="examples">
    <p class="tiny"><strong>For example</strong></p>
    {#each preview.examples as x}
      <p class="tiny wrap"><span class="muted">{x.song} →</span> {x.path}</p>
    {/each}
  </div>
{/if}
<div class="row">
  <button class="btn" disabled={!preview?.ok} onclick={saveTemplates}>Save templates</button>
  {#if changed}<button class="btn quiet" onclick={reset}>Back to the defaults</button>{/if}
</div>
<label class="check">
  <input type="checkbox" checked={s.music_write_tags} onchange={(e) => onsave({ music_write_tags: e.currentTarget.checked })} />
  <span>Write missing tags into the archived songs<br /><span class="tiny muted">A song filed by tags it lacked (from the
    version left out for it, or an old iTunes library) gets them written into its copy on the archive, so every player
    shows them. The original is never touched, and each copy's sound is checked to be bit-for-bit the original's; if it
    isn't, the original is copied unchanged. The copy is then no longer byte-for-byte the original: the manifest lists
    those songs. MP3, FLAC, M4A, Ogg and Opus only; songs already copied stay as they are.</span></span>
</label>
<label class="check">
  <input type="checkbox" checked={s.music_keep_player_files} onchange={(e) => onsave({ music_keep_player_files: e.currentTarget.checked })} />
  <span>Keep old player files<br /><span class="tiny muted">iTunes, Windows Media Player and Winamp databases and artwork
    caches. Your playlists, ratings and play counts are read from them either way; the files themselves only mean
    something to those players.</span></span>
</label>

<style>
  input[type='text'] {
    font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
    font-size: 14px;
    width: 100%;
  }
  .examples {
    border-left: 3px solid var(--border-strong);
    padding-left: 10px;
  }
  .bad-text {
    color: var(--bad);
  }
</style>
