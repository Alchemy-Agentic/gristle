import { exec } from 'node:child_process';

export function runCommand(command: string): void {
  exec(command);
}

// RegExp.prototype.exec, not a shell.
export function firstNumber(text: string) {
  return /[0-9]+/.exec(text);
}

// A placeholder in sample code, not a credential.
export const snippet = 'apiKey="${PLACEHOLDER_API_KEY_FOR_THE_DOCS}"';

// Prose with a SQL keyword, not a query.
export function describeFailure(name: string): string {
  return `Could not delete ${name}; select another`;
}
