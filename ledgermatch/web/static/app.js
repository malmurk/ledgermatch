"use strict";
// Small helpers. Every page also works without this file.

const find = (selector) => document.querySelector(selector);
const isBusy = () => document.body.classList.contains("is-busy");

function keysAreOn() {
  try { return localStorage.getItem("keys") !== "off"; } catch { return true; }
}

function showKeySwitch() {
  document.body.classList.toggle("no-keys", !keysAreOn());
  const button = find("[data-keys-switch]");
  if (button) {
    button.hidden = false;
    button.textContent = `Shortcut keys are ${keysAreOn() ? "on" : "off"}`;
  }
}

// After every page: show what needs this script, put the current queue line in view.
function prepare() {
  showKeySwitch();
  for (const element of document.querySelectorAll("[data-more],[data-use]")) element.hidden = false;
  const current = find(".next [aria-current]");
  if (current) {
    const list = current.closest(".next");
    list.scrollTop = Math.max(0, current.offsetTop - list.offsetTop - 120);
  }
  const opened = find(".rows .open a.row");
  if (opened) opened.focus({ preventScroll: true });
  addUp();
}

// Waiting

function setBusy(words) {
  document.body.classList.add("is-busy");
  const status = find(".busy");
  if (!status || !words) return;
  const label = document.createElement("span");
  label.textContent = `${words}...`;
  status.replaceChildren(label);
}

function setIdle() {
  document.body.classList.remove("is-busy");
  find(".busy")?.replaceChildren();
}

document.addEventListener("htmx:beforeRequest", (event) => {
  if (isBusy()) { event.preventDefault(); return; }
  find(".offline")?.setAttribute("hidden", "");
  setBusy(event.detail.elt.dataset.busy);
});
document.addEventListener("htmx:afterRequest", setIdle);
document.addEventListener("htmx:sendError", () => find(".offline")?.removeAttribute("hidden"));
document.addEventListener("htmx:afterSettle", prepare);
document.addEventListener("DOMContentLoaded", prepare);

// Keys

function moveRow(step) {
  const rows = [...document.querySelectorAll(".rows a.row")];
  if (!rows.length) return false;
  const at = rows.indexOf(document.activeElement);
  const next = rows[at < 0 ? (step > 0 ? 0 : rows.length - 1) : at + step];
  if (!next) return true;
  next.focus({ preventScroll: true });
  next.closest("tbody").scrollIntoView({ block: "nearest" });
  return true;
}

function press(key) {
  const target = find(`main [data-key="${key}"]`);
  if (!target) return false;
  target.click();
  if (target.tagName === "SUMMARY") target.parentElement.querySelector("input[name=reason]")?.focus();
  return true;
}

document.addEventListener("keydown", (event) => {
  if (event.key === "Escape") {
    const open = event.target.closest?.("details[open]");
    if (open) { open.open = false; open.querySelector("summary").focus(); }
    return;
  }
  if (event.ctrlKey || event.altKey || event.metaKey || event.repeat && !event.key.startsWith("Arrow")) return;
  if (event.target.closest?.("input,select,textarea,.who") || !keysAreOn() || isBusy()) return;
  const step = { ArrowDown: 1, j: 1, ArrowUp: -1, k: -1 }[event.key];
  let used = false;
  if (step) used = moveRow(step) || press(step > 0 ? "down" : "up");
  else if (event.key === "/") { find("#q")?.focus(); used = Boolean(find("#q")); }
  else if (/^[acr1-9]$/i.test(event.key)) used = press(event.key.toLowerCase());
  if (used) event.preventDefault();
});

document.addEventListener("click", (event) => {
  if (event.target.closest("[data-keys-switch]")) {
    try { localStorage.setItem("keys", keysAreOn() ? "off" : "on"); } catch { /* not kept */ }
    showKeySwitch();
  }
  const menu = find(".who[open]");
  if (menu && !menu.contains(event.target)) menu.open = false;
  const use = event.target.closest("[data-use]");
  if (use) useInvoice(use.dataset.use, use.dataset.amount);
  if (event.target.closest("[data-more]")) emptyRow(true)?.querySelector("select").focus();
});

document.addEventListener("change", (event) => {
  if (event.target.matches("[data-submit]")) event.target.form.requestSubmit();
  addUp();
});
document.addEventListener("input", addUp);

// Matching by hand

const partRows = () => [...document.querySelectorAll("[data-parts] tbody tr")];

function emptyRow(always) {
  const rows = partRows();
  const free = rows.find((row) => !row.querySelector("[name=invoice]").value && !row.querySelector("[name=amount]").value);
  if (free && !always) return free;
  if (!rows.length || rows.length >= 100) return null;
  const copy = rows.at(-1).cloneNode(true);
  for (const input of copy.querySelectorAll("input")) input.value = "";
  copy.querySelector("select").selectedIndex = 0;
  for (const field of copy.querySelectorAll("[aria-label]")) {
    field.setAttribute("aria-label", field.getAttribute("aria-label").replace(/\d+/, rows.length + 1));
  }
  rows.at(-1).after(copy);
  return copy;
}

function useInvoice(number, amount) {
  const row = emptyRow(false);
  if (!row) return;
  row.querySelector("[name=invoice]").value = number;
  row.querySelector("[name=amount]").value = amount;
  addUp();
}

// Whole cents, so the sum on the page is as exact as the one on the server.
function toMinor(text, digits) {
  const found = /^(-?)(\d+)(?:\.(\d+))?$/.exec(text.replaceAll(",", "").trim());
  if (!found || (found[3] ?? "").length > 3) return null;
  return BigInt(`${found[1]}${found[2]}${(found[3] ?? "").padEnd(digits, "0")}`);
}

function toWords(minor, digits) {
  const size = String(minor < 0n ? -minor : minor).padStart(digits + 1, "0");
  const whole = (digits ? size.slice(0, -digits) : size).replace(/\B(?=(\d{3})+$)/g, ",");
  return `${minor < 0n ? "-" : ""}${whole}${digits ? "." + size.slice(-digits) : ""}`;
}

function addUp() {
  const form = find("[data-parts]");
  if (!form) return;
  const line = form.querySelector("[data-sum]");
  const digits = Number(form.dataset.digits);
  const amounts = [...form.querySelectorAll("[name=amount]")].map((i) => i.value).filter(Boolean);
  const minors = amounts.map((text) => toMinor(text, digits));
  const covered = [...form.querySelectorAll("[data-amount]:checked")].map((box) => toMinor(box.dataset.amount, digits));
  if (minors.includes(null)) { line.textContent = "One amount is not a number like 1234.50"; line.classList.add("off"); return; }
  const add = (list) => list.reduce((sum, minor) => sum + minor, 0n);
  const target = toMinor(line.dataset.target, digits) + add(covered);
  const made = add(minors);
  line.classList.toggle("off", amounts.length > 0 && made !== target);
  line.textContent = made === target ? "The parts add up, to the cent."
    : `The parts make ${toWords(made, digits)}, the bank amount is ${toWords(target, digits)}.`;
}
