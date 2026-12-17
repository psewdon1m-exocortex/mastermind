import {Notice, TextFileView, TFile, WorkspaceLeaf, normalizePath} from "obsidian";
import {createHash} from "node:crypto";
import type MastermindBridge from "./main";

const viewType = "mastermind-scheme";
const extension = "scheme";
const protocol = 1;
const documentLimit = 512 * 1024;

type Graph = {
  elements: unknown[];
  lines: unknown[];
  groups?: unknown[];
  viewport: { x: number; y: number; zoom: number };
};
type Scheme = { format: "forge-scheme"; schemaVersion: 1; document: Graph };
type BrowserAsset = { version: string; protocol: number; script: string; style: string };

const initial: Scheme = {
  format: "forge-scheme", schemaVersion: 1,
  document: { elements: [], lines: [], viewport: { x: 0, y: 0, zoom: 1 } },
};
const encode = (document: Graph) => JSON.stringify({ ...initial, document }) + "\n";

function isGraph(value: unknown): value is Graph {
  if (!value || typeof value !== "object") return false;
  const graph = value as Graph;
  return Array.isArray(graph.elements) && Array.isArray(graph.lines) &&
    (graph.groups === undefined || Array.isArray(graph.groups)) &&
    graph.elements.length + (graph.groups?.length || 0) <= 500 && graph.lines.length <= 1000 &&
    !!graph.viewport && Number.isFinite(graph.viewport.x) && Number.isFinite(graph.viewport.y) &&
    Number.isFinite(graph.viewport.zoom) && graph.viewport.zoom >= 0.05 && graph.viewport.zoom <= 8 &&
    Buffer.byteLength(JSON.stringify(graph)) <= documentLimit;
}

export class SchemeView extends TextFileView {
  private contents = "";
  private baseline = "";
  private writing?: string;
  private writes: Promise<void> = Promise.resolve();
  private frame?: HTMLIFrameElement;
  private channel?: MessagePort;
  private loading?: AbortController;
  private timeout?: ReturnType<typeof setTimeout>;
  private active = false;

  constructor(leaf: WorkspaceLeaf, private readonly bridge: MastermindBridge) {
    super(leaf);
    this.contentEl.addClass("mastermind-scheme-view");
  }

  getViewType() { return viewType; }
  getDisplayText() { return this.file?.basename || "Scheme"; }
  getIcon() { return "workflow"; }
  getViewData() { return this.contents; }

  clear() {
    this.disconnect();
    this.contents = this.baseline = "";
    this.contentEl.empty();
  }

  setViewData(data: string, clear: boolean) {
    if (data === this.writing || (!clear && data === this.contents && this.frame)) {
      this.baseline = data;
      return;
    }
    this.disconnect();
    this.contentEl.empty();
    this.contents = this.baseline = data;
    try {
      if (Buffer.byteLength(data) > 1024 * 1024) throw new Error("Scheme file exceeds its size limit");
      const value = JSON.parse(data.replace(/^\uFEFF/, ""));
      if (value?.format !== "forge-scheme" || value.schemaVersion !== 1 || !isGraph(value.document)) {
        throw new Error("This file is not a Scheme v1 document");
      }
      void this.openEditor(value.document);
    } catch (error) {
      this.showError(error);
    }
  }

  async save(clear = false) {
    const file = this.file;
    const data = this.contents;
    this.writes = this.writes.catch(() => {}).then(async () => {
      if (!file || file !== this.file || data === this.baseline) return;
      const expected = this.baseline;
      this.writing = data;
      try {
        await this.app.vault.process(file, current => {
          if (current !== expected && current !== data) throw new Error("Scheme changed on disk");
          return data;
        });
        this.baseline = data;
        this.data = data;
      } catch (error) {
        new Notice("Scheme could not be saved: " + (error instanceof Error ? error.message : String(error)));
        throw error;
      } finally {
        this.writing = undefined;
      }
    });
    await this.writes;
    if (clear && file === this.file) this.clear();
  }

  setPaused(paused: boolean) {
    if (!this.frame) return;
    this.frame.inert = paused;
    if (paused) this.frame.blur();
  }

  protected async onClose() {
    this.disconnect();
    await super.onClose();
  }

  private disconnect() {
    this.loading?.abort();
    this.loading = undefined;
    this.channel?.close();
    this.channel = undefined;
    clearTimeout(this.timeout);
    this.frame?.remove();
    this.frame = undefined;
    this.active = false;
  }

  private showError(error: unknown) {
    this.disconnect();
    this.contentEl.empty();
    this.contentEl.createEl("p", { text: error instanceof Error ? error.message : String(error), attr: { role: "alert" } });
  }

  private async openEditor(document: Graph) {
    const loading = new AbortController();
    this.loading = loading;
    const status = this.contentEl.createEl("p", { text: "Loading Scheme…", attr: { role: "status" } });
    try {
      const asset = await this.bridge.core<BrowserAsset>("/scheme/editor", undefined, loading.signal);
      if (loading.signal.aborted) return;
      if (asset.protocol !== protocol || typeof asset.script !== "string" || !asset.script ||
          typeof asset.style !== "string" || /<\/script/i.test(asset.script) || /<\/style/i.test(asset.style)) {
        throw new Error("Incompatible Scheme editor package");
      }
      const hash = createHash("sha256").update(asset.script).digest("base64");
      const policy = "default-src 'none'; script-src 'sha256-" + hash +
        "'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'";
      const doc = this.contentEl.ownerDocument;
      const frame = doc.createElement("iframe");
      frame.title = "Scheme editor";
      frame.setAttribute("sandbox", "allow-scripts");
      frame.referrerPolicy = "no-referrer";
      frame.className = "mastermind-scheme-frame";
      this.frame = frame;
      frame.inert = this.bridge.paused;
      frame.addEventListener("load", () => {
        const channel = new MessageChannel();
        this.channel = channel.port1;
        let acknowledged = false;
        let savedGraph = JSON.stringify(document);
        channel.port1.onmessage = ({ data }) => {
          if (loading.signal.aborted) return;
          if (!acknowledged && data?.type === "ready" && data.protocol === protocol) {
            acknowledged = true;
            channel.port1.postMessage({ type: "initialize", document });
            return;
          }
          if (!acknowledged || data?.type !== "document" || !isGraph(data.document)) return;
          if (!this.active) {
            this.active = true;
            clearTimeout(this.timeout);
            status.remove();
          }
          const updated = JSON.stringify(data.document);
          if (this.bridge.paused || updated === savedGraph) return;
          savedGraph = updated;
          this.contents = encode(data.document);
          this.requestSave();
        };
        frame.contentWindow?.postMessage({ protocol }, "*", [channel.port2]);
      }, { once: true });
      // Only the verified editor code runs in the opaque frame. The channel carries the document alone.
      frame.srcdoc = '<!doctype html><html><meta charset="utf-8"><meta http-equiv="Content-Security-Policy" content="' +
        policy + '"><meta name="viewport" content="width=device-width, initial-scale=1">' +
        '<style>' + asset.style + '</style><div id="scheme-root"></div><script>' + asset.script + '</script></html>';
      this.timeout = setTimeout(() => this.showError(new Error("Scheme did not start. Reopen the file to retry.")), 12000);
      this.contentEl.append(frame);
    } catch (error) {
      if (!loading.signal.aborted) this.showError(error);
    }
  }
}

export function installScheme(bridge: MastermindBridge) {
  const label = "Create Scheme canvas";
  const createCanvas = async () => {
    try {
      const app = bridge.app;
      const parent = app.fileManager.getNewFileParent(app.workspace.getActiveFile()?.path || "");
      let number = 1;
      let path: string;
      do {
        path = normalizePath(parent.path + "/Untitled Scheme" + (number === 1 ? "" : " " + number) + "." + extension);
        number++;
      } while (app.vault.getAbstractFileByPath(path));
      const file: TFile = await app.vault.create(path, encode(initial.document));
      await app.workspace.getLeaf(true).openFile(file);
    } catch (error) {
      new Notice("Could not create Scheme: " + (error instanceof Error ? error.message : String(error)));
    }
  };

  bridge.registerView(viewType, leaf => new SchemeView(leaf, bridge));
  bridge.registerExtensions([extension], viewType);
  bridge.addCommand({ id: "create-scheme", name: label, callback: createCanvas });
  bridge.addRibbonIcon("workflow", label, () => { void createCanvas(); });
}

