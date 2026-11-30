// Numbers and dates the way people read them.

export function bytes(n) {
  if (n === null || n === undefined) return '?';
  let v = Number(n);
  const units = ['B', 'KB', 'MB', 'GB', 'TB'];
  let i = 0;
  while (Math.abs(v) >= 1000 && i < units.length - 1) {
    v /= 1000;
    i++;
  }
  if (i === 0) return `${Math.round(v)} B`;
  return `${v >= 100 ? v.toFixed(0) : v.toFixed(1)} ${units[i]}`;
}

export function count(n) {
  return n === null || n === undefined ? '?' : Number(n).toLocaleString('en-US');
}

export function rate(bps) {
  return bps ? `${bytes(bps)}/s` : '';
}

export function duration(s) {
  if (s === null || s === undefined) return '';
  s = Math.max(0, Math.round(s));
  if (s < 90) return 'about a minute';
  const m = Math.round(s / 60);
  if (m < 90) return `about ${m} min`;
  const h = Math.floor(m / 60);
  const mm = m % 60;
  return mm ? `about ${h} h ${mm} min` : `about ${h} h`;
}

export function date(iso) {
  if (!iso) return '';
  return new Date(iso).toLocaleDateString(undefined, { day: 'numeric', month: 'short', year: 'numeric' });
}

export function datetime(iso) {
  if (!iso) return '';
  return new Date(iso).toLocaleString(undefined, { day: 'numeric', month: 'short', hour: '2-digit', minute: '2-digit' });
}

export function ago(iso) {
  if (!iso) return '';
  const s = (Date.now() - new Date(iso).getTime()) / 1000;
  if (s < 60) return 'just now';
  if (s < 3600) return `${Math.round(s / 60)} min ago`;
  if (s < 86400) return `${Math.round(s / 3600)} h ago`;
  return date(iso);
}

export function mtime(ns) {
  if (!ns) return '';
  return new Date(Number(ns) / 1e6).toLocaleDateString(undefined, { day: 'numeric', month: 'short', year: 'numeric' });
}

export const HEALTH = {
  good: { tone: 'good', icon: '●', word: 'Good' },
  caution: { tone: 'warn', icon: '▲', word: 'Caution' },
  at_risk: { tone: 'bad', icon: '✕', word: 'At risk' },
  unknown: { tone: 'neutral', icon: '○', word: 'Unknown' },
};

export const FS_NAMES = {
  ntfs: 'NTFS', vfat: 'FAT', exfat: 'exFAT', hfsplus: 'HFS+ (Mac)', apfs: 'APFS (Mac)', ext4: 'ext4', ext3: 'ext3',
  ext2: 'ext2', xfs: 'XFS', btrfs: 'Btrfs', iso9660: 'CD/DVD image', udf: 'UDF',
};
export function fsName(fs) {
  return FS_NAMES[fs] || (fs || '?').toUpperCase();
}

export function plural(n, one, many = one + 's') {
  return `${count(n)} ${Number(n) === 1 ? one : many}`;
}

// File health (Phase 2): how a file's check came out.
export const GRADE = {
  corrupt: { tone: 'bad', icon: '✕', word: 'Damaged' },
  suspect: { tone: 'warn', icon: '▲', word: 'Worth a look' },
  healthy: { tone: 'good', icon: '●', word: 'Healthy' },
  unchecked: { tone: 'neutral', icon: '○', word: "Couldn't check" },
  pending: { tone: 'neutral', icon: '○', word: 'Not checked yet' },
};

export function seconds(s) {
  if (s === null || s === undefined) return '';
  s = Math.round(s);
  const h = Math.floor(s / 3600);
  const m = Math.floor((s % 3600) / 60);
  const ss = String(s % 60).padStart(2, '0');
  return h ? `${h}:${String(m).padStart(2, '0')}:${ss}` : `${m}:${ss}`;
}

export function previewUrl(hex, kind = 'thumb') {
  return `/api/preview/${hex}/${kind}`;
}
