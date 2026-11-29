export interface Label {
  id: string;
}

export function formatLabel(id: string): string {
  return id.trim().toUpperCase();
}

// The only function named `parse` in the repo.
export function parse(input: string): string[] {
  return input.split(',');
}

export function unusedExport(): number {
  return 1;
}
