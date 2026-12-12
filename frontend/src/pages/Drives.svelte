<script>
  import { api, live, toast } from '../lib/state.svelte.js';
  import { startScan } from '../lib/actions.js';
  import DriveCard from '../lib/components/DriveCard.svelte';
  import DeviceCard from '../lib/components/DeviceCard.svelte';
  import { bytes } from '../lib/format.js';

  let data = $state(null);
  let err = $state('');
  let filter = $state('all');
  let dev = $state(null);

  async function load() {
    try {
      data = await api.get('/api/drives');
      err = '';
    } catch (e) {
      err = e.message;
    }
    try {
      dev = (await api.get('/api/dev/drives')).drives;
    } catch {
      dev = null;
    }
  }
  $effect(() => {
    live.devicesRev;
    live.eventsRev;
    load();
  });

  const sources = $derived((data?.drives || []).filter((d) => d.role === 'source'));
  const dests = $derived((data?.drives || []).filter((d) => d.role === 'destination' || d.role === 'mirror'));
  const archive = $derived({
    destination: dests.filter((d) => d.role === 'destination').length,
    mirror: dests.filter((d) => d.role === 'mirror').length,
  });
  const destOrder = (d) => (d.role === 'destination' ? 0 : 1) * 10000 + (d.set_no || 1);
  const pending = $derived((data?.devices || []).filter((d) => !['matched', 'destination', 'mirror', 'ignored'].includes(d.state)));
  // Partitions that hold nothing of yours (EFI, recovery): one quiet line, not a card each.
  const setAside = $derived((data?.devices || []).filter((d) => d.state === 'ignored'));
  const shown = $derived(
    sources.filter((d) => filter === 'all' || (filter === 'connected' ? d.connected : d.attention.length > 0)),
  );
  const filters = $derived([
    ['all', `All (${sources.length})`],
    ['connected', `Connected (${sources.filter((d) => d.connected).length})`],
    ['attention', `Needs attention (${sources.filter((d) => d.attention.length).length})`],
  ]);

  async function plug(d) {
    try {
      await api.post(`/api/dev/drives/${d.kname}/${d.attached ? 'unplug' : 'plug'}`);
      toast(d.attached ? `Unplugged ${d.drive}` : `Plugged in ${d.drive}`);
      load();
    } catch (e) {
      toast(e.message, 'bad');
    }
  }
</script>

<main class="page">
  <div class="row between" style="align-items:flex-end">
    <div>
      <h1>Drives</h1>
      <p class="muted small">
        Sorted by risk: the drive whose loss would cost the most comes first. Every drive is set read-only before it's
        opened.
      </p>
    </div>
    <div class="chips" role="group" aria-label="Filter drives">
      {#each filters as [id, text]}
        <button class="chip" aria-pressed={filter === id} onclick={() => (filter = id)}>{text}</button>
      {/each}
    </div>
  </div>
  {#if err}<p class="note bad">{err}</p>{/if}

  {#if pending.length}
    <section class="stack" aria-label="Connected drives that need you">
      <h2>Just connected</h2>
      <div class="cards">
        {#each pending as d (d.kname)}
          <DeviceCard device={d} {archive} onchange={load} />
        {/each}
      </div>
    </section>
  {/if}

  {#if setAside.length}
    <p class="tiny muted">
      Also connected, with nothing to scan:
      {setAside.map((d) => `${(d.explanation || 'a system partition').split(':')[0]} on ${d.kname}, ${bytes(d.size)}`).join('; ')}.
    </p>
  {/if}

  {#if data}
    {#if shown.length}
      <div class="cards">
        {#each shown as d (d.id)}
          <DriveCard drive={d} onscan={(x) => startScan(x).then(load)} />
        {/each}
      </div>
    {:else if !sources.length && !pending.length}
      <div class="card stack">
        <h2>No drives yet</h2>
        <p>Plug in any drive. Within a few seconds it's set read-only, opened read-only and shown here for you to name.</p>
      </div>
    {:else}
      <p class="muted">No drives match this filter.</p>
    {/if}

    {#if dests.length}
      <section class="stack">
        <div class="row between">
          <h2>Archive disks</h2>
          <a class="small" href="/archive">Check and repair them on the Archive page</a>
        </div>
        {#each [...dests].sort((a, b) => destOrder(a) - destOrder(b)) as d (d.id)}
          <div class="card row between">
            <div>
              <h3>{d.label}</h3>
              <p class="small muted">
                {#if d.role === 'mirror'}{archive.mirror > 1 ? `Second-copy disk ${d.set_no}` : 'Second copy'}
                {:else}{archive.destination > 1 ? `Archive disk ${d.set_no}` : 'Archive disk'}{/if}
                · {(d.fs_type || '').toUpperCase()} · {d.connected ? 'connected, writable' : 'not connected'}
              </p>
            </div>
            <span class="badge {d.connected ? 'good' : 'neutral'}">{d.connected ? 'Connected' : 'Not connected'}</span>
          </div>
        {/each}
      </section>
    {/if}
  {/if}

  {#if dev}
    <section class="card stack" aria-labelledby="sim-h">
      <h2 id="sim-h">Simulated drives (dev mode)</h2>
      <p class="small muted">Plug and unplug fake drives to try things out. Unplugging during a scan works like pulling the cable.</p>
      <div class="table-box">
        <table>
          <tbody>
            {#each dev as d (d.kname)}
              <tr>
                <td><strong>{d.drive}</strong><br /><span class="tiny muted">{d.description}</span></td>
                <td style="text-align:right">
                  <button class="btn small {d.attached ? '' : 'primary'}" onclick={() => plug(d)}>{d.attached ? 'Unplug' : 'Plug in'}</button>
                </td>
              </tr>
            {/each}
          </tbody>
        </table>
      </div>
    </section>
  {/if}
</main>
