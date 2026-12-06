import { app } from "../../scripts/app.js";

const _handledOpenIds = new Set();

function sleep(ms) {
    return new Promise((resolve) => setTimeout(resolve, ms));
}

async function waitForComfyWorkspaceReady(timeoutMs = 7000) {
    const start = Date.now();
    while (Date.now() - start < timeoutMs) {
        const hasCanvas = Boolean(app && app.canvas && app.rootGraph);
        const wfStore = app?.extensionManager?.workflow;
        if (hasCanvas) {
            // Modern ComfyUI Frontend v1.x sets tabsRestored=true once startup tab restoration finishes
            if (!wfStore || wfStore.tabsRestored === undefined || wfStore.tabsRestored === true) {
                return wfStore || null;
            }
        }
        await sleep(80);
    }
    return app?.extensionManager?.workflow || null;
}

async function openRequestedWorkflow(payload) {
    if (!payload || typeof payload !== "object") return;
    const reqId = payload.reqId || "";
    if (reqId) {
        if (_handledOpenIds.has(reqId)) return;
        _handledOpenIds.add(reqId);
        if (_handledOpenIds.size > 32) {
            const first = _handledOpenIds.values().next().value;
            _handledOpenIds.delete(first);
        }
    }

    const wfStore = await waitForComfyWorkspaceReady(7000);
    // Small post-restore settle delay so Vue tab watchers finish initial sync
    await sleep(120);

    const rawRel = String(payload.relPath || "").replace(/\\/g, "/").replace(/^\/+/, "");
    const cleanRel = rawRel.startsWith("workflows/") ? rawRel.slice("workflows/".length) : rawRel;
    const storePath = cleanRel ? `workflows/${cleanRel}` : "";
    const fallbackName = String(payload.workflowName || cleanRel || "PH-CU-S Workflow.json");

    let wfObj = null;
    if (wfStore && storePath) {
        try {
            if (typeof wfStore.getWorkflowByPath === "function") {
                wfObj = wfStore.getWorkflowByPath(storePath);
                if (!wfObj && typeof wfStore.syncWorkflows === "function") {
                    await wfStore.syncWorkflows();
                    wfObj = wfStore.getWorkflowByPath(storePath);
                }
                if (!wfObj && typeof wfStore.loadWorkflows === "function") {
                    await wfStore.loadWorkflows();
                    wfObj = wfStore.getWorkflowByPath(storePath);
                }
            }
        } catch (err) {
            console.warn("[PH-CU-S] workflowStore lookup warning:", err);
        }
    }

    try {
        if (wfObj) {
            await wfObj.load();
            const graphData = payload.workflow || wfObj.activeState || wfObj.initialState;
            if (graphData) {
                console.log("[PH-CU-S] Opening persisted workflow tab:", storePath);
                await app.loadGraphData(graphData, true, true, wfObj);
                return;
            }
        }

        if (payload.workflow) {
            console.log("[PH-CU-S] Loading workflow JSON:", cleanRel || fallbackName);
            await app.loadGraphData(payload.workflow, true, true, cleanRel || fallbackName);
        }
    } catch (err) {
        console.error("[PH-CU-S] Failed to open requested workflow:", err);
    }
}

async function checkStartupOpenParam() {
    try {
        const currentUrl = new URL(window.location.href);
        const openId = currentUrl.searchParams.get("phcus_open");
        if (!openId) return;

        // Clean URL parameter immediately so manual browser refresh behaves normally
        currentUrl.searchParams.delete("phcus_open");
        window.history.replaceState({}, document.title, currentUrl.pathname + currentUrl.search + currentUrl.hash);

        const fetchUrl = new URL(`/phcus/open_workflow?id=${encodeURIComponent(openId)}`, window.location.origin);
        const resp = await fetch(fetchUrl.href, { cache: "no-store" });
        if (!resp.ok) return;
        const data = await resp.json();
        if (data && data.ok) {
            await openRequestedWorkflow(data);
        }
    } catch (err) {
        console.warn("[PH-CU-S] Startup workflow open skipped:", err);
    }
}

function connectBridge() {
    const url = new URL(`/phcus/ws?platform=cm`, window.location.href);
    url.protocol = url.protocol.replace("http", "ws");

    const ws = new WebSocket(url.href);

    ws.onopen = () => console.log("[PH-CU-S] bridge connected");

    ws.onmessage = async (event) => {
        try {
            const msg = JSON.parse(event.data);
            if (msg.openWorkflow) {
                await openRequestedWorkflow(msg.openWorkflow);
            }
            if (msg.loadWorkflow) {
                console.log("[PH-CU-S] loading workflow into graph");
                await app.loadGraphData(msg.loadWorkflow);
            }
            if (msg.loadAndQueue) {
                console.log("[PH-CU-S] loading workflow and queuing");
                await app.loadGraphData(msg.loadAndQueue);
                app.queuePrompt(0, 1);
            }
            if (msg.queue) {
                console.log("[PH-CU-S] queue prompt triggered");
                app.queuePrompt(0, 1);
            }
        } catch (e) {
            console.error("[PH-CU-S] message parse error", e);
        }
    };

    ws.onclose = () => {
        console.log("[PH-CU-S] bridge disconnected, retry in 2s");
        setTimeout(connectBridge, 2000);
    };

    ws.onerror = (e) => console.error("[PH-CU-S] bridge error", e);
}

app.registerExtension({
    name: "PHCUS.Bridge",
    async setup() {
        console.log("[PH-CU-S] extension loaded");
        connectBridge();
        checkStartupOpenParam();
    }
});
