// The site never runs inside another page's frame: a static website cannot send frame-ancestors,
// and a hidden frame could trick someone into clicking on a remote screen.
if (window.top !== window.self) {
  try { window.top.location.replace(window.location.href); } catch {}
  throw new Error("Screen Control does not run inside a frame.");
}
document.documentElement.classList.remove("booting");
