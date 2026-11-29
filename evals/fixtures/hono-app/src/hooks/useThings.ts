// Reached only through two `export *` barrels (hooks/index.ts, then lib/index.ts).
export function useThing(id: string) {
  return { id };
}

// Behind the same barrels, imported nowhere: dead.
export function useOrphan() {
  return null;
}
