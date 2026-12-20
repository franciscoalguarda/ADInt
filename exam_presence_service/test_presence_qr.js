const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const template = fs.readFileSync(path.join(__dirname, "templates", "presence.html"), "utf8");
const scripts = [...template.matchAll(/<script>([\s\S]*?)<\/script>/g)];
assert.equal(scripts.length, 1);

class Element {
    constructor(id) {
        this.id = id;
        this.listeners = {};
        this.files = [];
        this.disabled = false;
        this._value = "";
        this.textContent = "";
    }

    get value() { return this._value; }
    set value(value) {
        this._value = value;
        if (value === "") this.files = [];
    }

    addEventListener(name, callback) { this.listeners[name] = callback; }
    click() { this.clicked = true; }
    dispatch(name) { return this.listeners[name]({ currentTarget: this }); }
    focus() {}
}

const ids = [
    "presence-form", "presence-fields", "submit-presence", "presence-feedback",
    "exam_id", "civil_id_number", "take-photo", "qr_camera", "choose-image",
    "qr_image", "qr", "qr-feedback",
];
const elements = Object.fromEntries(ids.map(id => [id, new Element(id)]));
elements.exam_id.value = "1";
elements.exam_id.selectedOptions = [{ dataset: { courseId: "1" } }];
elements.exam_id.options = [{ value: "" }, { value: "1" }, { value: "2" }];

let payload = "27:1";
let activeInput;
let reducedResult = null;
let bitmapClosed = 0;
let objectUrls = 0;
let cameraTimer;
const stored = new Map();
const warnings = [];
const context = {
    document: {
        getElementById: id => elements[id],
        addEventListener() {},
        createElement: () => {
            const canvas = { width: 0, height: 0 };
            canvas.getContext = () => ({
                drawImage() {},
                getImageData: () => ({ data: new Uint8ClampedArray(4), width: canvas.width, height: canvas.height }),
            });
            return canvas;
        },
    },
    window: {
        listeners: {},
        addEventListener(name, callback) { this.listeners[name] = callback; },
        dispatch(name) { this.listeners[name](); },
        createImageBitmap: async () => ({ width: 400, height: 300, close() { bitmapClosed++; } }),
        jsQR: (data, width) => {
            if (width === 400 && reducedResult) return { data: reducedResult };
            return width === 800 ? { data: payload } : null;
        },
    },
    sessionStorage: {
        setItem: (key, value) => stored.set(key, value),
        getItem: key => stored.get(key) ?? null,
        removeItem: key => stored.delete(key),
    },
    URL: {
        createObjectURL(file) {
            assert.equal(activeInput.files[0], file);
            objectUrls++;
            return "blob:test";
        },
        revokeObjectURL() {},
    },
    Image: class {
        constructor() { this.naturalWidth = 4000; this.naturalHeight = 3000; }
        async decode() {}
    },
    setTimeout(callback, delay) {
        if (delay === 1500) {
            cameraTimer = callback;
            return "camera-timer";
        }
        return setTimeout(callback, delay);
    },
    clearTimeout(handle) {
        if (handle === "camera-timer") cameraTimer = null;
        else clearTimeout(handle);
    },
    Uint8ClampedArray,
    console: { warn: (...args) => warnings.push(args) },
};
vm.runInNewContext(scripts[0][1], { ...context });

async function selectPhoto(input) {
    activeInput = input;
    input.files = [{}];
    await input.dispatch("change");
}

async function main() {
    const camera = elements.qr_camera;
    elements["take-photo"].dispatch("click");
    assert.equal(camera.clicked, true);
    assert.match(elements["qr-feedback"].textContent, /câmara/);
    assert.equal(stored.get("presence-camera-exam"), "1");
    await selectPhoto(camera);
    assert.equal(elements["qr-feedback"].textContent, "Caderno 27 lido.");
    assert.equal(elements.qr.value, "27:1");
    assert.equal(stored.has("presence-camera-exam"), false);

    elements["choose-image"].dispatch("click");
    assert.equal(elements.qr.value, "");
    payload = "27:2";
    await selectPhoto(elements.qr_image);
    assert.match(elements["qr-feedback"].textContent, /outra disciplina/);
    assert.equal(elements.qr.value, "");

    elements["take-photo"].dispatch("click");
    camera.dispatch("cancel");
    assert.match(elements["qr-feedback"].textContent, /Nenhuma imagem selecionada/);
    assert.equal(stored.has("presence-camera-exam"), false);
    payload = "27:1";
    reducedResult = "27:1";
    elements["take-photo"].dispatch("click");
    const previousObjectUrls = objectUrls;
    await selectPhoto(camera);
    assert.equal(elements.qr.value, "27:1");
    assert.equal(objectUrls, previousObjectUrls);
    assert.ok(bitmapClosed > 0);

    context.window.createImageBitmap = async () => { throw new Error("bitmap unavailable"); };
    elements["choose-image"].dispatch("click");
    await selectPhoto(elements.qr_image);
    assert.equal(elements.qr.value, "27:1");
    assert.equal(objectUrls, previousObjectUrls + 1);
    assert.match(warnings[0][0], /versão reduzida/);

    let finishBitmap;
    context.window.createImageBitmap = () => new Promise(resolve => { finishBitmap = resolve; });
    elements["choose-image"].dispatch("click");
    const reading = selectPhoto(elements.qr_image);
    elements.exam_id.value = "2";
    elements.exam_id.dispatch("change");
    finishBitmap({ width: 400, height: 300, close() { bitmapClosed++; } });
    await reading;
    assert.equal(elements.qr.value, "");
    assert.equal(objectUrls, previousObjectUrls + 1);
    elements.exam_id.value = "1";
    elements.exam_id.dispatch("change");

    elements["take-photo"].dispatch("click");
    const cameraReading = selectPhoto(camera);
    assert.equal(stored.get("presence-camera-exam"), "reading:1");
    finishBitmap({ width: 400, height: 300, close() { bitmapClosed++; } });
    await cameraReading;
    assert.equal(elements.qr.value, "27:1");
    assert.equal(stored.has("presence-camera-exam"), false);

    elements["take-photo"].dispatch("click");
    context.window.dispatch("focus");
    assert.equal(typeof cameraTimer, "function");
    cameraTimer();
    assert.match(elements["qr-feedback"].textContent, /câmara ainda não devolveu/);
    assert.equal(stored.has("presence-camera-exam"), false);

    elements["take-photo"].dispatch("click");
    elements.exam_id.value = "";
    vm.runInNewContext(scripts[0][1], { ...context });
    assert.equal(elements.exam_id.value, "1");
    assert.match(elements["qr-feedback"].textContent, /página foi reiniciada/);
    assert.equal(stored.has("presence-camera-exam"), false);

    stored.set("presence-camera-exam", "reading:1");
    elements.exam_id.value = "";
    vm.runInNewContext(scripts[0][1], { ...context });
    assert.equal(elements.exam_id.value, "1");
    assert.match(elements["qr-feedback"].textContent, /reiniciada ao ler a fotografia/);
    assert.equal(stored.has("presence-camera-exam"), false);

    elements.exam_id.value = "";
    vm.runInNewContext(scripts[0][1], { ...context });
    assert.equal(elements["take-photo"].disabled, true);
    elements.exam_id.value = "1";
    context.window.dispatch("pageshow");
    assert.equal(elements["take-photo"].disabled, false);
    assert.equal(elements["choose-image"].disabled, false);
    assert.match(elements["qr-feedback"].textContent, /prova foi recuperada/i);
}

main().catch(error => {
    console.error(error);
    process.exitCode = 1;
});
