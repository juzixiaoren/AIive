/** An IME may report legacy keyCode 229 while committing its selected candidate. */
export function sendsMessage(event: KeyboardEvent): boolean {
  return event.key === "Enter" && !event.shiftKey && !event.isComposing && event.keyCode !== 229;
}
