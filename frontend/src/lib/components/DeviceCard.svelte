<script>
  import { api, toast } from '../state.svelte.js';
  import { bytes, fsName } from '../format.js';

  let { device, archive = { destination: false, mirror: false }, onchange = () => {} } = $props();
  let label = $state('');
  let codepage = $state('437');
  let mode = $state('register'); // register | destination | mirror
  let confirmText = $state('');
  let busy = $state(false);
  let err = $state('');

  const name = $derived(device.label || device.model || device.kname);
  const isFat = $derived(device.fstype === 'vfat');

  async function call(path, body, done) {
    busy = true;
    err = '';
    try {
      await api.post(path, body);
      toast(done);
      onchange();
    } catch (e) {
      err = e.message;
    } finally {
      busy = false;
    }
  }
  const register = (e) => {
    e.preventDefault();
    call(`/api/devices/${device.kname}/register`, { label, codepage: isFat ? codepage : undefined }, `“${label}” registered. Checking its health…`);
  };
  const confirm = (c) => call(`/api/devices/${device.kname}/confirm`, { volume_id: c.volume_id }, `Recognised as “${c.label}”.`);
  const destination = (e) => {
    e.preventDefault();
    const role = mode === 'mirror' ? 'mirror' : 'destination';
    call(`/api/devices/${device.kname}/destination`, { label, confirm: confirmText, role },
      role === 'mirror' ? 'Setting it up as the second copy…' : 'Setting it up as the destination…');
  };
</script>

<article class="card stack" class:attention={device.state === 'new' || device.state === 'ambiguous'}>
  <div class="row between">
    <h3>{device.state === 'ambiguous' ? 'Which drive is this?' : device.state === 'new' ? 'New drive connected' : name}</h3>
    <span class="badge {device.state === 'error' ? 'bad' : device.state === 'encrypted' ? 'warn' : 'info'}">
      {{ new: 'Needs a name', ambiguous: 'Please confirm', encrypted: 'Locked', error: "Couldn't open",
        unsupported: 'Not readable', ignored: 'Nothing to scan', matching: 'Identifying…', link_requested: 'Setting up…',
        dest_requested: 'Setting up…' }[device.state] ?? device.state}
    </span>
  </div>
  <p class="small muted">
    {name} · {fsName(device.fstype)} · {bytes(device.size)}{#if device.link} · {device.link}{/if}
    {#if device.serial}<br />Serial {device.serial}{/if}
  </p>

  {#if device.top_folders?.length && (device.state === 'new' || device.state === 'ambiguous')}
    <p class="small"><span class="muted">At the top:</span> {device.top_folders.slice(0, 8).join('  ')}</p>
  {/if}

  {#if device.state === 'ambiguous'}
    <p class="small">It looks like a drive you've registered before, but the evidence isn't conclusive.</p>
    {#each device.candidates as c}
      <div class="note neutral stack">
        <p><strong>{c.label}</strong></p>
        {#if c.reasons.length}<p class="small">Matches: {c.reasons.join(', ')}.</p>{/if}
        {#if c.against.length}<p class="small">Differs: {c.against.join(', ')}.</p>{/if}
        <div><button class="btn small primary" disabled={busy} onclick={() => confirm(c)}>Yes, it's “{c.label}”</button></div>
      </div>
    {/each}
    <p class="small muted">If it's none of these, give it a new name below.</p>
  {/if}

  {#if device.state === 'new' || device.state === 'ambiguous'}
    {#if mode === 'register'}
      <form class="stack" onsubmit={register}>
        <label class="stack small" style="gap:4px">
          <span>Name this drive (what you'd write on a sticker)</span>
          <input type="text" bind:value={label} placeholder="e.g. WD Passport 2014 – Photos" maxlength="80" required />
        </label>
        {#if isFat}
          <label class="stack small" style="gap:4px">
            <span>Codepage for very old short file names (usually 437; 850 for Western Europe; 852 for Central Europe)</span>
            <input type="text" inputmode="numeric" bind:value={codepage} maxlength="4" style="max-width:120px" />
          </label>
        {/if}
        <div class="row">
          <button class="btn primary" disabled={busy || !label.trim()}>Register as a source</button>
          {#if !archive.destination}
            <button type="button" class="btn quiet small" onclick={() => (mode = 'destination')}>Use as the destination instead…</button>
          {:else if !archive.mirror}
            <button type="button" class="btn quiet small" onclick={() => (mode = 'mirror')}>Use as the second copy instead…</button>
          {/if}
        </div>
        <p class="tiny muted">It stays read-only either way. Registering only gives it a name so it can be scanned.</p>
      </form>
    {:else}
      <form class="stack" onsubmit={destination}>
        {#if mode === 'mirror'}
          <p class="note warn">
            The second copy is kept identical to the destination, so losing either disk loses nothing. Archivist writes to
            it. Use a blank NTFS disk at least as big as the destination (the setup guide shows how to format it). A drive
            with your old files on it can't be the second copy.
          </p>
        {:else}
          <p class="note warn">
            The destination is the one disk Archivist writes to: the archive and catalog backups go there. Format it as NTFS
            first (the setup guide shows how). A drive with your old files on it can't be the destination.
          </p>
        {/if}
        <label class="stack small" style="gap:4px">
          <span>Name for the {mode === 'mirror' ? 'second copy' : 'destination'}</span>
          <input type="text" bind:value={label} placeholder={mode === 'mirror' ? 'e.g. Archive 8TB – copy' : 'e.g. Archive 8TB'} maxlength="80" required />
        </label>
        <label class="stack small" style="gap:4px">
          <span>Type the name again to confirm</span>
          <input type="text" bind:value={confirmText} maxlength="80" required />
        </label>
        <div class="row">
          <button class="btn danger" disabled={busy || !label.trim() || confirmText !== label}>
            {mode === 'mirror' ? 'Make it the second copy' : 'Make it the destination'}
          </button>
          <button type="button" class="btn quiet small" onclick={() => (mode = 'register')}>Back</button>
        </div>
      </form>
    {/if}
  {:else if device.state === 'encrypted' || device.state === 'unsupported' || device.state === 'ignored'}
    <p class="note {device.state === 'encrypted' ? 'warn' : 'neutral'}">{device.explanation}</p>
  {:else if device.state === 'error'}
    <p class="note bad">{device.error}</p>
    <div>
      <button class="btn small" disabled={busy} onclick={() => call(`/api/devices/${device.kname}/retry`, {}, 'Trying again…')}>Try again</button>
    </div>
  {/if}
  {#if err}<p class="note bad">{err}</p>{/if}
</article>
