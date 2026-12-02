/** Scroll a message (rendered by MessageThread) into view and focus it, for evidence links. */
export function scrollToMessage(messageId: string): boolean {
  const el = document.getElementById(`msg-${messageId}`);
  if (!el) return false;
  el.scrollIntoView?.({ behavior: "smooth", block: "center" });
  el.focus({ preventScroll: true });
  return true;
}
