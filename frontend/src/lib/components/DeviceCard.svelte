<script>
  import { api, toast } from '../state.svelte.js';
  import { bytes, datetime, fsName } from '../format.js';

  // archive: how many archive disks and second-copy disks are registered already.
  let { device, archive = { destination: 0, mirror: 0 }, onchange = () => {} } = $props();
  let label = $state('');
  let codepage = $state('437');
  let mode = $state('register'); // register | destination | mirror
  let wipe = $state(false); // erase it first (a new drive with nothing of yours on it)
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
    const as = role === 'mirror' ? `second-copy disk ${nextNo}` : `archive disk ${nextNo}`;
    if (wipe) {
      call(`/api/devices/${device.kname}/erase`,
        { label, confirm: confirmText, role, expect: { uuid: device.uuid, listing_hash: device.listing_hash } },
        `Erasing it and setting it up as ${as}…`);
    } else {
      call(`/api/devices/${device.kname}/destination`, { label, confirm: confirmText, role }, `Setting it up as ${as}…`);
    }
  };
  const nextNo = $derived((mode === 'mirror' ? archive.mirror : archive.destination) + 1);
  // Erasing it, or erasing that didn't finish: what it's to become.
  const attempt = $derived(device.erase_attempt || {});
  const becoming = (lbl, role) => `“${lbl}”, ${role === 'mirror' ? 'for the second copy' : 'for the archive'}`;
  const finish = () => call(`/api/devices/${device.kname}/finish-erase`, {}, 'Erasing it again…');
  const found = $derived(device.erase?.found || []);
  const foundText = $derived(found.length > 4 ? `${found.slice(0, 4).join(', ')} and ${found.length - 4} more` : found.join(', '));
  function use(m, erase = false) {
    mode = m;
    wipe = erase;
    const n = (m === 'mirror' ? archive.mirror : archive.destination) + 1;
    if (!label) label = m === 'mirror' ? (n > 1 ? `Archive copy ${n}` : 'Archive copy') : n > 1 ? `Archive ${n}` : 'Archive';
  }
</script>

<article class="card stack" class:attention={device.state === 'new' || device.state === 'ambiguous'}>
  <div class="row between">
    <h3>{device.state === 'ambiguous' ? 'Which drive is this?' : device.state === 'new' ? 'New drive connected' : name}</h3>
    <span class="badge {device.state === 'error' || device.state === 'erase_failed' ? 'bad' : device.state === 'encrypted' ? 'warn' : 'info'}">
      {{ new: 'Needs a name', ambiguous: 'Please confirm', encrypted: 'Locked', error: "Couldn't open",
        unsupported: 'Not readable', ignored: 'Nothing to scan', matching: 'Identifying…', link_requested: 'Setting up…',
        dest_requested: 'Setting up…', erase_requested: 'Erasing…', erasing: 'Erasing…', erased: 'Setting up…',
        erase_failed: "Erase didn't finish" }[device.state] ?? device.state}
    </span>
  </div>
  <p class="small muted">
    {name} · {fsName(device.fstype)} · {bytes(device.size)}{#if device.link}{' · '}{device.link}{/if}
    {#if device.serial}<br />Serial {device.serial}{/if}
  </p>

  {#if device.top_folders?.length && (device.state === 'new' || device.state === 'ambiguous')}
    <p class="small"><span class="muted">At the top:</span> {device.top_folders.slice(0, 8).join(' · ')}</p>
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
          {#if device.usable}
            <button type="button" class="btn quiet small" onclick={() => use('destination')}>
              {archive.destination ? `Use as archive disk ${archive.destination + 1} instead…` : 'Use for the archive instead…'}
            </button>
            {#if archive.destination}
              <button type="button" class="btn quiet small" onclick={() => use('mirror')}>
                {archive.mirror ? `Use as second-copy disk ${archive.mirror + 1} instead…` : 'Use for the second copy instead…'}
              </button>
            {/if}
          {:else if device.erase}
            <button type="button" class="btn quiet small" onclick={() => use('destination', true)}>
              {archive.destination ? `Erase it for archive disk ${archive.destination + 1}…` : 'Erase and use for the archive…'}
            </button>
            {#if archive.destination}
              <button type="button" class="btn quiet small" onclick={() => use('mirror', true)}>
                {archive.mirror ? `Erase it for second-copy disk ${archive.mirror + 1}…` : 'Erase and use for the second copy…'}
              </button>
            {/if}
          {/if}
        </div>
        {#if device.erase_error}
          <p class="note warn small">Erasing it didn't start: {device.erase_error} Nothing on it was changed.</p>
        {/if}
        {#if device.erase}
          <p class="note neutral small">
            {#if found.length}
              Only its maker's software is on it ({foundText}). If you want it for the archive, Archivist can erase it
              and format it as NTFS.
            {:else}
              It's empty, but it can't be an archive disk formatted as it is ({fsName(device.fstype)}). Archivist can
              erase it and format it as NTFS.
            {/if}
          </p>
        {:else if device.why_not && device.own_files}
          <p class="small muted">{device.why_not}</p>
        {:else if device.why_not}
          <p class="note neutral small">{device.why_not}</p>
        {/if}
        <p class="tiny muted">Registering it as a source keeps it read-only: it only gets a name so it can be scanned.</p>
      </form>
    {:else}
      <form class="stack" onsubmit={destination}>
        {#if wipe}
          <div class="note bad stack" style="gap:6px">
            <p><strong>Erasing deletes everything on this drive.</strong> It can't be undone.</p>
            <p class="small">{device.model || name} · {bytes(device.size)} · {fsName(device.fstype)}{#if device.serial}{' · serial '}{device.serial}{/if}</p>
            <p class="small">
              On it now: {found.length ? foundText : 'nothing'}{#if device.erase?.used != null}{' '}({bytes(device.erase.used)} used){/if}.
              Archivist checked that this is only what a maker puts on a new drive, and checks again just before erasing.
            </p>
            <p class="small">
              It's then formatted as NTFS and becomes {mode === 'mirror' ? `second-copy disk ${nextNo}: it holds the same
              files as the archive disks` : `archive disk ${nextNo}`}.
            </p>
          </div>
        {:else if mode === 'mirror'}
          <p class="note warn">
            The second copy holds the same files as the archive disks, so losing any one disk loses nothing. Each archive
            disk's copy goes whole onto one second-copy disk: a disk the same size holds one archive disk, a disk twice the
            size holds two. Archivist writes to it. Use a blank NTFS disk (the setup guide shows how to format it). A drive
            with your old files on it can't be part of the second copy.
          </p>
        {:else}
          <p class="note warn">
            Archive disks are the only disks Archivist writes to: the archive, and catalog backups, go there.
            {#if archive.destination}This one becomes archive disk {archive.destination + 1}: copying fills the disks in
              order.{/if}
            Use a blank disk formatted as NTFS (the setup guide shows how). A drive with your old files on it can't be an
            archive disk.
          </p>
        {/if}
        <label class="stack small" style="gap:4px">
          <span>Name for {mode === 'mirror' ? 'second-copy' : 'archive'} disk {nextNo} (what you'd write on a sticker)</span>
          <input type="text" bind:value={label} placeholder={mode === 'mirror' ? 'e.g. Archive copy' : 'e.g. Archive 1'} maxlength="80" required />
        </label>
        <label class="stack small" style="gap:4px">
          <span>Type the name again to confirm</span>
          <input type="text" bind:value={confirmText} maxlength="80" required />
        </label>
        <div class="row">
          <button class="btn danger" disabled={busy || !label.trim() || confirmText !== label}>
            {wipe ? 'Erase and make it ' : 'Make it '}{mode === 'mirror' ? `second-copy disk ${nextNo}` : `archive disk ${nextNo}`}
          </button>
          <button type="button" class="btn quiet small" onclick={() => (mode = 'register')}>Back</button>
        </div>
      </form>
    {/if}
  {:else if device.state === 'erasing' || device.state === 'erase_requested'}
    <p class="note neutral small">
      Erasing it and formatting it as NTFS{#if device.requested_label}, to become
        {becoming(device.requested_label, device.requested_role)}{/if}. On a big or slow drive formatting can take
      several minutes: leave it plugged in.
    </p>
  {:else if device.state === 'erase_failed'}
    <div class="note bad stack" style="gap:6px">
      <p>
        Archivist started erasing this drive{#if attempt.at}{' '}on {datetime(attempt.at)}{/if}, but it didn't
        finish{#if attempt.error}: {attempt.error}{:else}.{/if}
      </p>
      <p class="small">
        Nothing of yours was on it: Archivist checked before it started. Finishing erases it again and formats it as
        NTFS{#if attempt.label}, to become {becoming(attempt.label, attempt.role)}{/if}. If it fails again, try another
        USB port or cable: the drive or its connection may be failing.
      </p>
    </div>
    <div>
      <button class="btn small primary" disabled={busy || !attempt.label} onclick={finish}>Finish erasing</button>
    </div>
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
