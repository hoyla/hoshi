// Controlled inspection order makes the edit-while-inspecting race repeatable.
const received = [];
let releaseSlow;
window.fetch = async (path, opts) => {
  const languages = [{code: "en", name: "English", common: true}];
  const engineInfo = {ok: true, formats: [".txt", ".docx"], languages};
  let body;
  if (path === "/api/config") {
    body = {libre: engineInfo, gemma: {...engineInfo, default_model: "test", models: ["test"], bundle_models: ["test"]}};
  } else if (path === "/api/history") {
    body = {translations: []};
  } else if (path === "/api/inspect") {
    const text = opts.body.get("text");
    const name = text === null ? opts.body.get("file").name : text;
    if (text === "slow") await new Promise(resolve => { releaseSlow = resolve; });
    body = {upload: name, name, pasted: text !== null, ext: text === null ? "docx" : "txt",
      gemma: {ok: true, words: 1}, libre: {ok: true}, detected: {code: "en", confidence: 90}};
  } else if (path === "/api/translate") {
    received.push(JSON.parse(opts.body).upload);
    body = {state: "cancelled"};
  } else {
    throw new Error(path);
  }
  return {ok: true, json: async () => body};
};

async function checkInput() {
  const id = key => document.getElementById(key);
  const wait = ms => new Promise(resolve => setTimeout(resolve, ms));
  async function until(check) {
    for (let n = 0; n < 100; n++) {
      if (check()) return;
      await wait(20);
    }
    throw new Error("Timed out waiting for " + check);
  }
  const ready = () => !id("choose").hidden && !id("go").disabled;
  function edit(text) {
    id("text").value = text;
    id("text").dispatchEvent(new Event("input"));
  }
  function assert(condition, message) { if (!condition) throw new Error(message); }
  const verdict = document.createElement("output");
  verdict.id = "test-verdict";
  document.body.append(verdict);
  try {
    id("tab-text").click();
    edit("first draft");
    await until(ready);
    edit("slow");
    id("go").click();
    assert(!received.length, "Submitted the previous inspection while editing");
    await until(() => releaseSlow);
    edit("corrected draft");
    await until(ready);
    releaseSlow();
    await wait(20);
    id("go").click();
    await until(() => received.length === 1);
    assert(received[0] === "corrected draft", "A late inspection replaced the correction");
    await until(ready);
    edit("   ");
    assert(!ready(), "Empty text is translatable");
    id("tab-file").click();
    assert(!ready(), "An empty file tab retained the paste");
    const files = new DataTransfer();
    files.items.add(new File(["fixture"], "spanish.docx"));
    id("file").files = files.files;
    id("file").dispatchEvent(new Event("change"));
    await until(ready);
    assert(id("libre-outcome").textContent === "Keep the document layout", "Missing document choice");
    id("tab-text").click();
    assert(!ready(), "An empty text tab retained the document");
    id("tab-file").click();
    await until(ready);
    id("go").click();
    await until(() => received.length === 2);
    assert(received[1] === "spanish.docx", "Wrong document after switching tabs");
    verdict.textContent = "passed";
  } catch (error) {
    verdict.textContent = error.message;
  }
}
