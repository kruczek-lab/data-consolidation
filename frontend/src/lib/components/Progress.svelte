<script>
  let { value = null, paused = false } = $props();
  const width = $derived(value === null ? 30 : Math.max(0, Math.min(100, value)));
</script>

<div class="bar" class:indeterminate={value === null} aria-hidden="true">
  <div class="fill" class:paused style="width: {width}%"></div>
</div>

<style>
  .bar {
    height: 10px;
    background: var(--border);
    border-radius: 999px;
    overflow: hidden;
  }
  .fill {
    height: 100%;
    background: var(--accent);
    border-radius: 999px;
    transition: width 600ms ease;
  }
  .fill.paused {
    background: var(--muted);
  }
  .indeterminate .fill {
    animation: slide 1.6s ease-in-out infinite;
  }
  @keyframes slide {
    from {
      transform: translateX(-100%);
    }
    to {
      transform: translateX(340%);
    }
  }
  @media (prefers-reduced-motion: reduce) {
    .indeterminate .fill {
      animation: none;
    }
  }
</style>
