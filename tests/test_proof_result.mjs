import assert from "node:assert/strict";
import {readFile} from "node:fs/promises";
import test from "node:test";

// Import the browser module without adding a Node package or frontend dependency.
const source = await readFile(new URL("../static/js/proof-result.js", import.meta.url), "utf8");
const {ProofResult} = await import("data:text/javascript;base64," + Buffer.from(source).toString("base64"));

function fixture() {
  const elements = new Map();
  const document = {getElementById(id) {
    if (!elements.has(id)) elements.set(id, {
      textContent: "", hidden: false, disabled: false, dataset: {},
      removeAttribute(name) { delete this[name]; },
    });
    return elements.get(id);
  }};
  return {view: new ProofResult(document), get: id => document.getElementById(id)};
}

const proof = {
  nodeId: "proof-node",
  statement: "theorem t : True := by",
  leanCode: "theorem t : True := by\n  trivial",
  axioms: "'t' does not depend on any axioms",
  sha256: "recorded-source-digest",
  environment: {leanToolchain: "leanprover/lean4:pinned", mathlibRevision: "pinned-mathlib-revision"},
};

test("historical completed status and model claims do not establish an audited proof", () => {
  const {view, get} = fixture();
  const answer = "I proved the theorem. <script>untrusted()</script>";
  view.show({status: "completed", finalAnswer: answer,
    report: {proofNode: "old-node", axioms: proof.axioms}}, "legacy-session");
  assert.equal(get("proof-artifact").hidden, true);
  assert.equal(get("proof-result-status").dataset.verified, "false");
  assert.equal(get("download-proof").href, undefined);
  assert.equal(get("proof-explanation-title").textContent, "Saved result");
  assert.match(get("proof-explanation-note").textContent, /not presented as an audited proof/);
  assert.equal(get("final-answer").textContent, answer);
});

test("audited source is independent of the explanation and exposes reproduction metadata", () => {
  const {view, get} = fixture();
  view.show({status: "completed", proof, finalAnswer: "A model explanation."}, "session-a");
  assert.equal(get("proof-artifact").hidden, false);
  assert.equal(get("verified-proof-source").textContent, proof.leanCode);
  assert.equal(get("proof-axioms").textContent, proof.axioms);
  assert.equal(get("proof-toolchain").textContent, proof.environment.leanToolchain);
  assert.equal(get("proof-mathlib").textContent, proof.environment.mathlibRevision);
  assert.equal(get("proof-digest").textContent, proof.sha256);
  assert.equal(get("download-proof").href, "/api/session/session-a/proof");
  assert.equal(get("final-answer").textContent, "A model explanation.");
  assert.match(get("proof-explanation-note").textContent, /not checked by Lean/);
});

test("proof remains available while explanation is pending or unavailable", () => {
  const {view, get} = fixture();
  for (const explanationStatus of ["pending", "failed", "unavailable"]) {
    view.show({status: "completed", proof, finalAnswer: proof.leanCode,
      report: {explanationStatus}}, "session-a");
    assert.equal(get("proof-artifact").hidden, false);
    assert.equal(get("proof-explanation").hidden, false);
    assert.equal(get("final-answer").textContent, "");
    assert.match(get("proof-explanation-note").textContent,
      explanationStatus === "pending" ? /Preparing/ : /unavailable/);
  }
});

test("switching sessions clears the prior proof, explanation and download link", () => {
  const {view, get} = fixture();
  view.show({status: "completed", proof, finalAnswer: "Old explanation"}, "session-a");
  get("proof-copy-feedback").textContent = "Copied";
  view.show({status: "running", finalAnswer: ""}, "session-b");
  assert.equal(get("proof-artifact").hidden, true);
  assert.equal(get("verified-proof-source").textContent, "");
  assert.equal(get("download-proof").href, undefined);
  assert.equal(get("final-answer").textContent, "");
  assert.equal(get("proof-explanation").hidden, true);
  assert.equal(get("proof-copy-feedback").textContent, "");
  assert.match(get("proof-result-status").textContent, /Searching/);
});

test("partial proof payloads cannot show a verification badge or download", () => {
  const {view, get} = fixture();
  for (const key of ["nodeId", "statement", "leanCode", "axioms"]) {
    const partial = {...proof, [key]: ""};
    view.show({status: "completed", proof: partial}, "session-a");
    assert.equal(get("proof-result-status").dataset.verified, "false");
    assert.equal(get("download-proof").href, undefined);
  }
});

test("clipboard errors leave a usable source and download with actionable feedback", async () => {
  const {view, get} = fixture();
  const previous = Object.getOwnPropertyDescriptor(globalThis, "navigator");
  Object.defineProperty(globalThis, "navigator", {configurable: true,
    value: {clipboard: {writeText: async () => { throw new Error("Permission denied"); }}}});
  try {
    view.show({status: "completed", proof}, "session-a");
    await view.copySource();
    assert.match(get("proof-copy-feedback").textContent, /download the .lean file/);
    assert.equal(get("verified-proof-source").textContent, proof.leanCode);
    assert.equal(get("download-proof").href, "/api/session/session-a/proof");
  } finally {
    if (previous) Object.defineProperty(globalThis, "navigator", previous);
    else delete globalThis.navigator;
  }
});

test("copy uses the audited source and does not update a newly opened session", async () => {
  const {view, get} = fixture();
  let finish;
  let copied;
  const previous = Object.getOwnPropertyDescriptor(globalThis, "navigator");
  Object.defineProperty(globalThis, "navigator", {configurable: true, value: {clipboard: {
    writeText(text) { copied = text; return new Promise(resolve => { finish = resolve; }); },
  }}});
  try {
    view.show({status: "completed", proof, finalAnswer: "Do not copy this explanation"}, "session-a");
    const copying = view.copySource();
    view.show(null, "session-b");
    finish();
    await copying;
    assert.equal(copied, proof.leanCode);
    assert.equal(get("proof-copy-feedback").textContent, "");
  } finally {
    if (previous) Object.defineProperty(globalThis, "navigator", previous);
    else delete globalThis.navigator;
  }
});
