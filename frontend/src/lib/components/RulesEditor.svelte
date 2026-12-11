<script>
  // The rules that decide what to keep: their order, which are on, what may be left out automatically,
  // and from what size a suggestion is worth asking about. Preview shows what a change would do before saving.
  import { api, toast } from '../state.svelte.js';
  import { bytes } from '../format.js';

  let desc = $state(null);
  let draft = $state(null);
  let preview = $state(null);
  let busy = $state(false);
  let err = $state('');

  const copy = (x) => JSON.parse(JSON.stringify(x));
  async function load() {
    try {
      desc = await api.get('/api/rules');
      draft = copy(desc.rules);
      preview = null;
      err = '';
    } catch (e) {
      err = e.message;
    }
  }
  load();

  const dirty = $derived(desc && draft && JSON.stringify(draft) !== JSON.stringify(desc.rules));
  const isDefault = $derived(desc && draft && JSON.stringify(draft) === JSON.stringify(desc.defaults));
  function info(chainKey, ruleKey) {
    return desc.chains.find((c) => c.key === chainKey)?.rules.find((r) => r.key === ruleKey) || { label: ruleKey, help: '' };
  }
  function move(chainKey, i, d) {
    const list = draft.chains[chainKey];
    const j = i + d;
    if (j < 0 || j >= list.length) return;
    [list[i], list[j]] = [list[j], list[i]];
    preview = null;
  }
  function changed() {
    preview = null;
  }
  async function doPreview() {
    busy = true;
    try {
      preview = await api.post('/api/rules/preview', { rules: draft });
    } catch (e) {
      toast(e.message, 'bad');
    } finally {
      busy = false;
    }
  }
  async function save() {
    busy = true;
    try {
      desc = await api.put('/api/rules', { rules: draft });
      draft = copy(desc.rules);
      preview = null;
      toast('Saved. Deciding again with the new rules…');
    } catch (e) {
      toast(e.message, 'bad');
    } finally {
      busy = false;
    }
  }
  let mb = $derived(draft ? Math.round(draft.review_min_bytes / 1e5) / 10 : 5);
</script>

{#if err}<p class="note bad">{err}</p>{/if}
{#if desc && draft}
  <div class="stack">
    <p class="small muted">
      When the same thing is stored more than once, these rules pick the copy to keep, in order: the first rule that
      tells the copies apart decides. Open a group to change it. Nothing that exists only once is ever affected, and only certain cases leave anything
      out. Your own choices always win over the rules.
    </p>

    {#each desc.chains as chain (chain.key)}
      <details class="chain">
        <summary>
          <strong>{chain.label}</strong><br />
          <span class="tiny muted order">{draft.chains[chain.key].filter((r) => r.on).map((r) => info(chain.key, r.key).label).join(' → ')}</span>
        </summary>
        <p class="tiny muted">{chain.help}</p>
        <ol class="rules">
          {#each draft.chains[chain.key] as r, i (r.key)}
            {@const m = info(chain.key, r.key)}
            <li class:off={!r.on}>
              <label class="rule-check">
                <input type="checkbox" bind:checked={r.on} onchange={changed} />
                <span><strong>{i + 1}. {m.label}</strong><br /><span class="tiny muted">{m.help}</span></span>
              </label>
              <span class="arrows">
                <button class="btn small quiet" disabled={i === 0} onclick={() => move(chain.key, i, -1)} aria-label="Move {m.label} up">↑</button>
                <button class="btn small quiet" disabled={i === draft.chains[chain.key].length - 1} onclick={() => move(chain.key, i, 1)} aria-label="Move {m.label} down">↓</button>
              </span>
            </li>
          {/each}
          {#if chain.key !== 'photo' && chain.key !== 'music'}
            <li class="fixed">
              <span class="small"><strong>Last: {desc.tiebreak.label}</strong><br /><span class="tiny muted">{desc.tiebreak.help}</span></span>
            </li>
          {/if}
        </ol>
      </details>
    {/each}

    <details class="chain">
      <summary>
        <strong>Left out without asking</strong><br />
        <span class="tiny muted order">{desc.auto_drop.filter((a) => draft.auto_drop[a.key]).map((a) => a.label).join(', ') || 'Nothing: everything becomes a suggestion'}</span>
      </summary>
      <p class="tiny muted">
        Only when a version is certainly a worse copy of the best one. A photo must match closely, with a matching name,
        folder or camera time; a song must have the same sound, length and loudness, with a matching title, file name or
        album and track. Bursts, edits, remasters and live versions are never left out. Switch one off and those cases
        become suggestions instead.
      </p>
      {#each desc.auto_drop as a (a.key)}
        <label class="check">
          <input type="checkbox" bind:checked={draft.auto_drop[a.key]} onchange={changed} />
          <span><strong>{a.label}</strong><br /><span class="tiny muted">{a.help}</span></span>
        </label>
      {/each}
    </details>

    <label class="small row" style="gap:8px">
      <span>Ask me about a suggestion when it would save at least</span>
      <input type="number" min="0" max="100000" step="0.5" value={mb} style="width:100px"
        onchange={(e) => { draft.review_min_bytes = Math.max(0, Math.round(Number(e.currentTarget.value) * 1e6)); changed(); }} />
      <span>MB</span>
    </label>
    <p class="tiny muted">Smaller ones keep both copies without asking. Cases where the rules disagree are always shown.</p>

    {#if preview}
      <div class="note {preview.changed_groups || preview.moved_files ? 'info' : 'neutral'} stack" style="gap:6px">
        <p><strong>{preview.text}</strong></p>
        {#if preview.suggestions !== undefined}<p class="small">Suggestions for you afterwards: {preview.suggestions}.</p>{/if}
        {#if preview.examples?.length}
          <ul class="examples small">
            {#each preview.examples as x}
              <li><span class="muted">Before:</span> {x.before}<br /><span class="muted">After:</span> {x.after}</li>
            {/each}
          </ul>
        {/if}
      </div>
    {/if}

    <div class="row">
      <button class="btn" disabled={busy || !dirty} onclick={doPreview}>Preview changes</button>
      <button class="btn primary" disabled={busy || !dirty} onclick={save}>Save and decide again</button>
      {#if dirty}<button class="btn quiet" disabled={busy} onclick={() => { draft = copy(desc.rules); preview = null; }}>Discard changes</button>{/if}
      {#if !isDefault}<button class="btn quiet" disabled={busy} onclick={() => { draft = copy(desc.defaults); preview = null; }}>Back to the defaults</button>{/if}
    </div>
    <p class="tiny muted">Rules version {desc.version || 'default'}. Saving keeps your own choices and decides everything else again; it takes a moment.</p>
  </div>
{:else if !err}
  <p class="muted small">Loading…</p>
{/if}

<style>
  .chain {
    border: 1px solid var(--border);
    border-radius: 12px;
    padding: 10px 14px;
    min-width: 0;
  }
  .chain[open] {
    display: flex;
    flex-direction: column;
    gap: 6px;
  }
  .chain summary {
    cursor: pointer;
    min-height: 32px;
  }
  .order {
    display: inline-block;
    margin-left: 18px;
  }
  .rules {
    list-style: none;
    margin: 0;
    padding: 0;
    display: flex;
    flex-direction: column;
  }
  .rules li {
    display: flex;
    gap: 8px;
    align-items: flex-start;
    justify-content: space-between;
    padding: 6px 0;
  }
  .rules li + li {
    border-top: 1px solid var(--border);
  }
  .rules li.off .rule-check > span {
    color: var(--muted);
  }
  .rule-check {
    display: flex;
    gap: 10px;
    align-items: flex-start;
    cursor: pointer;
    padding-top: 4px;
    font-size: 15px;
  }
  .rule-check input {
    margin-top: 3px;
    flex: none;
  }
  .arrows {
    display: flex;
    flex: none;
  }
  .arrows .btn {
    min-width: 40px;
    padding: 0;
  }
  .fixed {
    padding-left: 28px !important;
  }
  .examples {
    margin: 0;
    padding-left: 18px;
    display: flex;
    flex-direction: column;
    gap: 6px;
  }
</style>
