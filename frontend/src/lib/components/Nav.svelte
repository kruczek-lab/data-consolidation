<script>
  import { untrack } from 'svelte';
  import { route, live, api, reviewInfo } from '../state.svelte.js';

  const GEAR = 'M12 9a3 3 0 1 1 0 6 3 3 0 0 1 0-6zM12 2v3m0 14v3M2 12h3m14 0h3M5 5l2 2m10 10 2 2M5 19l2-2M17 7l2-2';
  const JOBS = 'M4 6h16M4 12h10M4 18h6';
  const HOME = { href: '/', label: 'Home', icon: 'M3 11l9-7 9 7v9a1 1 0 0 1-1 1h-5v-6h-6v6H4a1 1 0 0 1-1-1z' };
  const DRIVES = { href: '/drives', label: 'Drives', icon: 'M4 5h16a1 1 0 0 1 1 1v4a1 1 0 0 1-1 1H4a1 1 0 0 1-1-1V6a1 1 0 0 1 1-1zm0 8h16a1 1 0 0 1 1 1v4a1 1 0 0 1-1 1H4a1 1 0 0 1-1-1v-4a1 1 0 0 1 1-1z' };
  const REVIEW = { href: '/review', label: 'Review', icon: 'M9 11l3 3 8-8M20 12v7a1 1 0 0 1-1 1H5a1 1 0 0 1-1-1V5a1 1 0 0 1 1-1h11' };
  const DUPS = { href: '/duplicates', label: 'Duplicates', icon: 'M8 8h11v11H8zM5 16V5h11' };
  const MUSIC = { href: '/music', label: 'Music', icon: 'M9 18V6l10-2v12M9 18a2 2 0 1 1-4 0 2 2 0 0 1 4 0zm10-2a2 2 0 1 1-4 0 2 2 0 0 1 4 0z' };
  const PLAN = { href: '/plan', label: 'Plan', icon: 'M9 5h10M9 12h10M9 19h10M4 5h1M4 12h1M4 19h1' };
  const ARCHIVE = { href: '/archive', label: 'Archive', icon: 'M3 4h18v5H3zM5 9v11h14V9M10 13h4' };
  const HEALTH = { href: '/health', label: 'Health', icon: 'M3 12h4l3-7 4 14 3-7h4' };
  const SEARCH = { href: '/search', label: 'Search', icon: 'M11 4a7 7 0 1 1 0 14 7 7 0 0 1 0-14zm9 16-4.5-4.5' };
  // On a phone the bottom bar keeps five tabs: Jobs and Settings move to icons in the top bar, and
  // Duplicates, Music, Health and Archive are reached from Home (Duplicates also from Review, Archive from Plan).
  const items = [HOME, DRIVES, REVIEW, PLAN, SEARCH];
  const desk = [HOME, DRIVES, REVIEW, DUPS, MUSIC, HEALTH, PLAN, ARCHIVE, SEARCH, { href: '/jobs', label: 'Jobs', icon: JOBS }, { href: '/settings', label: 'Settings', icon: GEAR }];

  function active(href) {
    if (href === '/') return route.path === '/';
    if (href === '/search') return route.path === '/search' || route.path === '/browse';
    // On a phone Duplicates has no tab of its own: it belongs with Review.
    if (href === '/review' && route.path.startsWith('/duplicates') && matchMedia('(max-width: 760px)').matches) return true;
    if (href === '/plan' && route.path === '/archive' && matchMedia('(max-width: 760px)').matches) return true;
    return route.path === href || route.path.startsWith(href + '/');
  }
  const running = $derived(live.jobs.filter((j) => j.state === 'running').length);

  // Refresh the count of suggestions when a job starts or finishes (deciding runs as a job).
  let lastJobs = null;
  $effect(() => {
    const now = live.jobs.map((j) => `${j.id}:${j.state}`).join(',');
    untrack(() => {
      if (now === lastJobs) return;
      lastJobs = now;
      api.get('/api/review').then((r) => (reviewInfo.suggestions = r.suggestions)).catch(() => {});
    });
  });
</script>

<header class="top">
  <a class="brand" href="/">
    <svg width="26" height="26" viewBox="0 0 28 28" aria-hidden="true"
      ><rect x="3" y="4" width="22" height="7" rx="2" fill="none" stroke="currentColor" stroke-width="2" /><rect
        x="3" y="13" width="22" height="7" rx="2" fill="none" stroke="currentColor" stroke-width="2"
      /><path d="M8 24h12" stroke="currentColor" stroke-width="2" stroke-linecap="round" /></svg
    >
    <span>Archivist</span>
  </a>
  <nav class="desk" aria-label="Main">
    {#each desk as it}
      <a href={it.href} aria-current={active(it.href) ? 'page' : undefined}
        >{it.label}{#if it.href === '/jobs' && running}<span class="count">{running}</span>{/if}{#if it.href === '/review' && reviewInfo.suggestions}<span
            class="count" title="{reviewInfo.suggestions} suggestions">{reviewInfo.suggestions}</span>{/if}</a
      >
    {/each}
  </nav>
  <a class="gear jobs-icon" href="/jobs" aria-label="Jobs{running ? `, ${running} running` : ''}" aria-current={active('/jobs') ? 'page' : undefined}>
    <svg width="22" height="22" viewBox="0 0 24 24" aria-hidden="true" fill="none" stroke="currentColor" stroke-width="2"
      stroke-linecap="round" stroke-linejoin="round"><path d={JOBS} /></svg
    >
    {#if running}<span class="count dot-count">{running}</span>{/if}
  </a>
  <a class="gear" href="/settings" aria-label="Settings" aria-current={active('/settings') ? 'page' : undefined}>
    <svg width="22" height="22" viewBox="0 0 24 24" aria-hidden="true" fill="none" stroke="currentColor" stroke-width="2"
      stroke-linecap="round" stroke-linejoin="round"><path d={GEAR} /></svg
    >
  </a>
  <div class="pills">
    {#if !live.workerAlive}
      <span class="badge bad">Worker stopped</span>
    {/if}
    {#if live.dryRun}
      <span class="badge warn" title="Nothing is copied until you approve a plan and press Start copying on the Plan page.">
        <span class="dot" aria-hidden="true"></span> <span>Dry run<span class="long">: nothing is copied</span></span>
      </span>
    {:else}
      <a class="badge info" href="/plan" title="Dry run is off: the approved plan is being copied. Turn dry run back on in Settings.">
        <span class="dot" aria-hidden="true"></span> <span>Copying<span class="long">: dry run is off</span></span>
      </a>
    {/if}
  </div>
</header>

<nav class="tabs-bottom" aria-label="Main">
  {#each items as it}
    <a href={it.href} aria-current={active(it.href) ? 'page' : undefined}>
      <svg width="22" height="22" viewBox="0 0 24 24" aria-hidden="true" fill="none" stroke="currentColor" stroke-width="2"
        stroke-linecap="round" stroke-linejoin="round"><path d={it.icon} /></svg
      >
      <span>{it.label}</span>
      {#if it.href === '/review' && reviewInfo.suggestions}<span class="count tab-count" aria-label="{reviewInfo.suggestions} suggestions">{reviewInfo.suggestions > 99 ? '99+' : reviewInfo.suggestions}</span>{/if}
    </a>
  {/each}
</nav>

<style>
  .top {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 8px 20px;
    padding: 10px clamp(16px, 3vw, 24px);
    background: var(--surface);
    border-bottom: 1px solid var(--border);
    position: sticky;
    top: 0;
    z-index: 20;
  }
  .brand {
    display: flex;
    align-items: center;
    gap: 10px;
    min-height: 44px;
    color: var(--accent);
    text-decoration: none;
    font-weight: 750;
    font-size: 19px;
  }
  .brand span {
    color: var(--ink);
  }
  .desk {
    display: flex;
    gap: 2px;
    flex: 1 1 auto;
  }
  .desk a {
    display: flex;
    align-items: center;
    gap: 6px;
    min-height: 44px;
    padding: 0 12px;
    border-radius: 8px;
    color: var(--ink-2);
    text-decoration: none;
    font-weight: 550;
  }
  .desk a[aria-current='page'] {
    background: var(--accent-bg);
    color: var(--accent-ink);
    font-weight: 650;
  }
  .pills a.badge {
    text-decoration: none;
  }
  .pills {
    display: flex;
    gap: 6px;
    margin-left: auto;
  }
  .dot {
    width: 8px;
    height: 8px;
    border-radius: 50%;
    background: currentColor;
  }
  .count {
    background: var(--accent);
    color: #fff;
    font-size: 12px;
    font-weight: 700;
    border-radius: 999px;
    padding: 0 7px;
  }
  .tabs-bottom {
    display: none;
  }
  .gear {
    display: none;
  }
  @media (max-width: 760px) {
    .desk {
      display: none;
    }
    .gear {
      display: flex;
      order: 2;
      align-items: center;
      justify-content: center;
      width: 44px;
      height: 44px;
      border-radius: 10px;
      color: var(--ink-2);
    }
    .jobs-icon {
      position: relative;
    }
    .dot-count {
      position: absolute;
      top: 2px;
      right: 0;
    }
    .gear[aria-current='page'] {
      background: var(--accent-bg);
      color: var(--accent-ink);
    }
    .pills {
      order: 1;
    }
    .long {
      display: none;
    }
    .pills .badge {
      font-size: 12px;
    }
    .tabs-bottom {
      display: grid;
      grid-template-columns: repeat(5, minmax(0, 1fr));
      position: fixed;
      left: 0;
      right: 0;
      bottom: 0;
      height: calc(64px + env(safe-area-inset-bottom));
      padding-bottom: env(safe-area-inset-bottom);
      background: var(--surface);
      border-top: 1px solid var(--border);
      z-index: 30;
    }
    .tabs-bottom a {
      position: relative;
      display: flex;
      flex-direction: column;
      align-items: center;
      justify-content: center;
      gap: 2px;
      color: var(--ink-2);
      text-decoration: none;
      font-size: 12px;
      font-weight: 550;
    }
    .tab-count {
      position: absolute;
      top: 4px;
      left: calc(50% + 6px);
      font-size: 11px;
      padding: 0 6px;
    }
    .tabs-bottom a[aria-current='page'] {
      color: var(--accent-ink);
      font-weight: 700;
    }
  }
</style>
