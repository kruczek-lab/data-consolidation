<script>
  import { onMount } from 'svelte';
  import { route, session, checkSession, startLive, stopLive, toasts, dismissToast } from './lib/state.svelte.js';
  import Nav from './lib/components/Nav.svelte';
  import Login from './pages/Login.svelte';
  import Home from './pages/Home.svelte';
  import Drives from './pages/Drives.svelte';
  import Drive from './pages/Drive.svelte';
  import Jobs from './pages/Jobs.svelte';
  import Search from './pages/Search.svelte';
  import Browse from './pages/Browse.svelte';
  import Settings from './pages/Settings.svelte';
  import Health from './pages/Health.svelte';
  import Duplicates from './pages/Duplicates.svelte';
  import FolderCompare from './pages/FolderCompare.svelte';
  import Review from './pages/Review.svelte';
  import Music from './pages/Music.svelte';
  import Plan from './pages/Plan.svelte';
  import Archive from './pages/Archive.svelte';

  onMount(checkSession);

  $effect(() => {
    if (session.loggedIn) startLive();
    else stopLive();
  });

  const page = $derived.by(() => {
    const p = route.path;
    if (p === '/' || p === '') return { component: Home, title: 'Home' };
    if (p === '/drives') return { component: Drives, title: 'Drives' };
    const m = p.match(/^\/drives\/(\d+)$/);
    if (m) return { component: Drive, title: 'Drive', props: { id: Number(m[1]) } };
    if (p === '/jobs') return { component: Jobs, title: 'Jobs' };
    if (p === '/health') return { component: Health, title: 'Health' };
    if (p === '/duplicates') return { component: Duplicates, title: 'Duplicates' };
    const fc = p.match(/^\/duplicates\/folders\/(\d+)$/);
    if (fc) return { component: FolderCompare, title: 'Folder copies', props: { id: Number(fc[1]) } };
    if (p === '/review') return { component: Review, title: 'Review' };
    if (p === '/music') return { component: Music, title: 'Music' };
    if (p === '/plan') return { component: Plan, title: 'Plan' };
    if (p === '/archive') return { component: Archive, title: 'Archive' };
    if (p === '/search') return { component: Search, title: 'Search' };
    if (p === '/browse') return { component: Browse, title: 'Browse' };
    if (p === '/settings') return { component: Settings, title: 'Settings' };
    return { component: null, title: 'Not found' };
  });

  $effect(() => {
    document.title = `${page.title} · Archivist`;
  });
</script>

{#if !session.checked}
  <div class="page"><p class="muted">Loading…</p></div>
{:else if !session.loggedIn}
  <Login />
{:else}
  <Nav />
  {#if page.component}
    {#key route.path}
      <page.component {...page.props ?? {}} />
    {/key}
  {:else}
    <main class="page">
      <h1>Page not found</h1>
      <p><a href="/">Go to Home</a></p>
    </main>
  {/if}
{/if}

<div class="toasts" aria-live="polite">
  {#each toasts.items as t (t.id)}
    <div class="toast {t.tone}" class:has-action={t.action}>
      <span>{t.text}</span>
      {#if t.action}
        <button class="toast-btn" onclick={() => { dismissToast(t.id); t.action.run(); }}>{t.action.label}</button>
      {/if}
    </div>
  {/each}
</div>

<style>
  .toasts {
    position: fixed;
    left: 16px;
    right: 16px;
    bottom: 84px;
    display: flex;
    flex-direction: column;
    align-items: center;
    gap: 8px;
    pointer-events: none;
    z-index: 50;
  }
  .toast {
    background: var(--hero);
    color: var(--hero-ink);
    border-radius: 12px;
    padding: 10px 16px;
    font-size: 15px;
    max-width: 640px;
    box-shadow: 0 6px 24px rgb(0 0 0 / 0.2);
  }
  .toast.has-action {
    pointer-events: auto;
    display: flex;
    align-items: center;
    gap: 14px;
    padding: 6px 8px 6px 16px;
  }
  .toast-btn {
    min-height: 40px;
    padding: 0 14px;
    border-radius: 8px;
    border: 1px solid var(--hero-accent);
    background: transparent;
    color: var(--hero-accent);
    font: inherit;
    font-weight: 700;
    cursor: pointer;
  }
  .toast.bad {
    background: var(--bad);
    color: #fff;
  }
  @media (min-width: 761px) {
    .toasts {
      bottom: 24px;
    }
  }
</style>
