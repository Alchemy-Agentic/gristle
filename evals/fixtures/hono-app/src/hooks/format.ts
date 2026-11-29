// Used through a namespace import (`import * as fmt`), never by name.
export function shout(text: string) {
  return text.toUpperCase();
}

export function whisper(text: string) {
  return text.toLowerCase();
}
