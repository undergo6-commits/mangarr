import assert from "node:assert/strict";
import { after, test } from "node:test";
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { createServer } from "vite";

const server = await createServer({ server: { middlewareMode: true, hmr: false }, appType: "custom" });
after(() => server.close());
const { SettingsSection, SettingsSectionsProvider, sectionId } = await server.ssrLoadModule("/src/components/SettingsSection.tsx");

const section = createElement(SettingsSection, { title: "Root Folders" }, createElement("p", null, "body text"));
const withState = (open) => createElement(SettingsSectionsProvider, {
  state: { isOpen: (id) => open.includes(id), toggle() {} },
}, section);

test("a section outside the Settings page is shown open with a plain heading", () => {
  const html = renderToStaticMarkup(section);
  assert.match(html, /<h3>Root Folders<\/h3>/);
  assert.doesNotMatch(html, / hidden=/);
  assert.match(html, /body text/);
});

test("on the Settings page a closed section keeps its content but hides it", () => {
  const html = renderToStaticMarkup(withState([]));
  assert.match(html, /aria-expanded="false"/);
  assert.match(html, /class="settings-section collapsible collapsed"/);
  assert.match(html, /hidden=""[^>]*>.*body text/s);
});

test("an open section shows its content", () => {
  const html = renderToStaticMarkup(withState([sectionId("Root Folders")]));
  assert.equal(sectionId("Download Client — qBittorrent"), "download-client-qbittorrent");
  assert.match(html, /aria-expanded="true"/);
  assert.doesNotMatch(html, / hidden=/);
});
