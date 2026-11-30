<script>
  // A file's thumbnail from the preview cache, or a plain icon for its kind.
  import { previewUrl } from '../format.js';
  let { hex = null, has = false, kind = 'other', size = 56, grade = null, alt = '' } = $props();
  let failed = $state(false);
  const icons = {
    photo: 'M4 6h16v12H4zM4 15l4-4 4 4 3-3 5 5M15 9.5a1 1 0 1 0 0 .1',
    raw: 'M4 6h16v12H4zM4 15l4-4 4 4 3-3 5 5',
    image: 'M4 6h16v12H4zM4 15l4-4 4 4 3-3 5 5',
    video: 'M4 7h11v10H4zM15 10l5-3v10l-5-3',
    audio: 'M9 18V6l10-2v12M9 18a2 2 0 1 1-4 0 2 2 0 0 1 4 0zm10-2a2 2 0 1 1-4 0 2 2 0 0 1 4 0z',
    document: 'M7 3h7l5 5v13H7zM14 3v5h5M10 13h6M10 17h6',
    archive: 'M4 7h16v13H4zM4 7l2-3h12l2 3M10 11h4',
    other: 'M7 3h7l5 5v13H7zM14 3v5h5',
  };
</script>

<span class="thumb {grade || ''}" style="width:{size}px;height:{size}px">
  {#if hex && has && !failed}
    <img src={previewUrl(hex)} {alt} loading="lazy" decoding="async" onerror={() => (failed = true)} />
  {:else}
    <svg width={size * 0.5} height={size * 0.5} viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.6"
      stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d={icons[kind] || icons.other} /></svg>
  {/if}
</span>

<style>
  .thumb {
    flex: none;
    display: inline-flex;
    align-items: center;
    justify-content: center;
    border-radius: 8px;
    overflow: hidden;
    background: var(--surface-2);
    color: var(--muted);
    border: 1px solid var(--border);
  }
  .thumb.corrupt {
    border: 2px solid var(--bad);
  }
  .thumb.suspect {
    border: 2px solid var(--warn);
  }
  img {
    width: 100%;
    height: 100%;
    object-fit: cover;
  }
</style>
