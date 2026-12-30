/* global process, Buffer, fetch, FormData, Blob, setTimeout, clearTimeout */
import assert from "node:assert/strict";
import { spawn, spawnSync } from "node:child_process";
import fs from "node:fs";
import net from "node:net";
import os from "node:os";
import path from "node:path";
import { after, before, describe, it } from "node:test";
import { fileURLToPath } from "node:url";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const WEB_DIR = path.resolve(__dirname, "..");
const REPO_ROOT = path.resolve(WEB_DIR, "..", "..");
const API_DIR = path.join(REPO_ROOT, "apps", "api");

function findPython() {
  const candidates = [
    process.env.PYTHON,
    path.join(REPO_ROOT, ".venv", "bin", "python"),
    path.join(API_DIR, ".venv", "bin", "python"),
  ].filter(Boolean);
  for (const candidate of candidates) {
    if (fs.existsSync(candidate)) return candidate;
  }
  return "python3";
}

function getFreePort() {
  return new Promise((resolve, reject) => {
    const server = net.createServer();
    server.unref();
    server.on("error", reject);
    server.listen(0, "127.0.0.1", () => {
      const address = server.address();
      if (!address || typeof address === "string") {
        server.close(() => reject(new Error("Could not allocate port")));
        return;
      }
      const { port } = address;
      server.close(() => resolve(port));
    });
  });
}

function buildPdfBytes(text) {
  const lines = text.split("\n");
  const escaped = lines.map((line) =>
    line.replaceAll("\\", "\\\\").replaceAll("(", "\\(").replaceAll(")", "\\)"),
  );
  const stream =
    "BT /F1 12 Tf 16 TL 40 700 Td " +
    escaped.map((line) => `(${line}) Tj`).join(" T* ") +
    " ET";
  const objects = [
    "<< /Type /Catalog /Pages 2 0 R >>",
    "<< /Type /Pages /Kids [5 0 R] /Count 1 >>",
    "<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    `<< /Length ${Buffer.byteLength(stream, "latin1")} >>\nstream\n${stream}\nendstream`,
    "<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources << /Font << /F1 3 0 R >> >> /Contents 4 0 R >>",
  ];
  let result = "%PDF-1.4\n";
  const offsets = [0];
  objects.forEach((obj, idx) => {
    offsets.push(Buffer.byteLength(result, "latin1"));
    result += `${idx + 1} 0 obj\n${obj}\nendobj\n`;
  });
  const xrefOffset = Buffer.byteLength(result, "latin1");
  result += `xref\n0 ${offsets.length}\n0000000000 65535 f \n`;
  for (const offset of offsets.slice(1)) {
    result += `${String(offset).padStart(10, "0")} 00000 n \n`;
  }
  result += `trailer\n<< /Size ${offsets.length} /Root 1 0 R >>\nstartxref\n${xrefOffset}\n%%EOF\n`;
  return Buffer.from(result, "latin1");
}

async function waitForHealth(baseUrl, timeoutMs = 15000) {
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    try {
      const res = await fetch(`${baseUrl}/health`);
      if (res.ok) {
        const body = await res.json();
        if (body.status === "ok") return;
      }
    } catch {
      // Server still booting.
    }
    await new Promise((resolve) => setTimeout(resolve, 150));
  }
  throw new Error(`Timed out waiting for live backend health at ${baseUrl}`);
}

async function apiJson(baseUrl, userId, apiPath, options = {}) {
  const headers = {
    Authorization: `Bearer ${userId}`,
    ...(options.headers ?? {}),
  };
  let body = options.body;
  if (body !== undefined && !(body instanceof FormData)) {
    headers["Content-Type"] = "application/json";
    body = JSON.stringify(body);
  }
  const response = await fetch(`${baseUrl}${apiPath}`, {
    method: options.method ?? "GET",
    headers,
    body,
  });
  const text = await response.text();
  let json = null;
  if (text) {
    try {
      json = JSON.parse(text);
    } catch {
      json = text;
    }
  }
  return { status: response.status, ok: response.ok, body: json, response };
}

describe("live-backend end-to-end journey", () => {
  let tempDir;
  let serverProc;
  let baseUrl;
  let serverStderr = "";

  const USER_1 = "e2e-user-1";
  const USER_2 = "e2e-user-2";

  const state = {
    selfProfileId: null,
    familyProfileId: null,
    ingestionId: null,
    partId: null,
    recordId: null,
    observationId: null,
    conversationId: null,
  };

  before(async () => {
    tempDir = fs.mkdtempSync(path.join(os.tmpdir(), "med-app-e2e-"));
    const dbPath = path.join(tempDir, "e2e.db");
    const storageRoot = path.join(tempDir, "storage");
    fs.mkdirSync(storageRoot, { recursive: true });

    const python = findPython();
    const env = {
      ...process.env,
      ENVIRONMENT: "local",
      DEV_AUTH_ENABLED: "true",
      EXTRACTION_RUN_INLINE: "true",
      DATABASE_URL: `sqlite:///${dbPath}`,
      LOCAL_STORAGE_ROOT: storageRoot,
    };

    const migrate = spawnSync(python, ["-m", "alembic", "upgrade", "head"], {
      cwd: API_DIR,
      env,
      encoding: "utf8",
    });
    assert.equal(
      migrate.status,
      0,
      `alembic upgrade head failed:\n${migrate.stdout}\n${migrate.stderr}`,
    );

    const port = await getFreePort();
    baseUrl = `http://127.0.0.1:${port}`;
    serverProc = spawn(
      python,
      [
        "-m",
        "uvicorn",
        "app.main:app",
        "--host",
        "127.0.0.1",
        "--port",
        String(port),
        "--log-level",
        "warning",
      ],
      {
        cwd: API_DIR,
        env,
        stdio: ["ignore", "ignore", "pipe"],
      },
    );
    serverProc.stderr.on("data", (chunk) => {
      serverStderr += chunk.toString();
    });

    await waitForHealth(baseUrl);
  });

  after(async () => {
    if (serverProc && !serverProc.killed) {
      serverProc.kill("SIGTERM");
      await new Promise((resolve) => {
        const timer = setTimeout(() => {
          serverProc.kill("SIGKILL");
          resolve();
        }, 3000);
        serverProc.once("exit", () => {
          clearTimeout(timer);
          resolve();
        });
      });
    }
    if (tempDir && fs.existsSync(tempDir)) {
      fs.rmSync(tempDir, { recursive: true, force: true });
    }
    assert.equal(
      serverStderr.includes("Traceback"),
      false,
      `Unexpected backend traceback:\n${serverStderr}`,
    );
  });

  it("1. completes Account 1 onboarding through the live onboarding routes", async () => {
    const initial = await apiJson(baseUrl, USER_1, "/account/onboarding");
    assert.equal(initial.status, 200, JSON.stringify(initial.body));
    assert.equal(initial.body.status, "not_started");

    const selfProfile = await apiJson(
      baseUrl,
      USER_1,
      "/account/onboarding/self-profile",
      {
        method: "PUT",
        body: { display_name: "Asha Rao", sex: "female" },
      },
    );
    assert.equal(selfProfile.status, 200, JSON.stringify(selfProfile.body));
    assert.equal(selfProfile.body.relationship, "self");
    state.selfProfileId = selfProfile.body.id;

    const reportedAt = "2026-09-01T10:00:00Z";
    const healthCtx = await apiJson(
      baseUrl,
      USER_1,
      `/profiles/${state.selfProfileId}/health-context`,
      {
        method: "POST",
        body: {
          reported_age: 42,
          age_reported_at: reportedAt,
          entered_weight: "64.5",
          weight_unit: "kg",
          weight_reported_at: reportedAt,
        },
      },
    );
    assert.equal(healthCtx.status, 201, JSON.stringify(healthCtx.body));

    const conditions = await apiJson(
      baseUrl,
      USER_1,
      `/profiles/${state.selfProfileId}/attested-conditions`,
      {
        method: "PUT",
        body: { entries: [{ title: "Hypothyroidism", details: {} }] },
      },
    );
    assert.equal(conditions.status, 200, JSON.stringify(conditions.body));

    const medications = await apiJson(
      baseUrl,
      USER_1,
      `/profiles/${state.selfProfileId}/attested-medications`,
      {
        method: "PUT",
        body: { entries: [] },
      },
    );
    assert.equal(medications.status, 200, JSON.stringify(medications.body));

    const completed = await apiJson(baseUrl, USER_1, "/account/onboarding");
    assert.equal(completed.status, 200, JSON.stringify(completed.body));
    assert.equal(completed.body.status, "completed");
  });

  it("2. adds a family member profile for Account 1", async () => {
    const created = await apiJson(baseUrl, USER_1, "/profiles", {
      method: "POST",
      body: { display_name: "Ravi Rao", relationship: "father", sex: "male" },
    });
    assert.equal(created.status, 201, JSON.stringify(created.body));
    assert.equal(created.body.display_name, "Ravi Rao");
    state.familyProfileId = created.body.id;

    const listed = await apiJson(baseUrl, USER_1, "/profiles");
    assert.equal(listed.status, 200);
    assert.equal(listed.body.length, 2);
  });

  it("3. uploads a PDF, checks Feed & Drive, reviews candidates, corrects observation, verifies memory, and chats", async () => {
    const pdfContent = buildPdfBytes(
      "Lab report\nPatient: Asha Rao\nReport date: 2026-09-01\nHemoglobin 13.2 g/dL\nTablet Metformin 500 mg\nPatient has asthma.",
    );
    const formData = new FormData();
    formData.append(
      "uploads",
      new Blob([pdfContent], { type: "application/pdf" }),
      "asha-sep-2026.pdf",
    );
    formData.append("provisional_profile_id", state.selfProfileId);
    formData.append("display_filename", "Asha Sep 2026 Lab.pdf");

    const uploaded = await apiJson(
      baseUrl,
      USER_1,
      "/ingestions/direct-file",
      {
        method: "POST",
        body: formData,
      },
    );
    assert.equal(uploaded.status, 201, JSON.stringify(uploaded.body));
    state.ingestionId = uploaded.body.ingestion.id;
    state.partId = uploaded.body.parts[0].id;
    assert.ok(uploaded.body.record, "Expected exact patient match to create a record");
    state.recordId = uploaded.body.record.id;

    // Feed check
    const feed = await apiJson(baseUrl, USER_1, "/feed?order=upload_date");
    assert.equal(feed.status, 200, JSON.stringify(feed.body));
    assert.ok(
      feed.body.items.some((item) => item.id === state.ingestionId),
      "Uploaded report should appear in Feed",
    );

    // Fetch extraction details
    const extraction = await apiJson(
      baseUrl,
      USER_1,
      `/ingestions/${state.ingestionId}/extraction`,
    );
    assert.equal(extraction.status, 200, JSON.stringify(extraction.body));
    assert.ok(extraction.body.metadata_candidates.length > 0);
    assert.ok(extraction.body.memory_candidates.length > 0);
    assert.ok(extraction.body.observations.length > 0);

    // Review metadata and prescription/condition candidates
    const decisions = [
      ...extraction.body.metadata_candidates.map((cand) => ({
        candidate_type: "metadata",
        candidate_id: cand.id,
        action: "confirm",
      })),
      ...extraction.body.memory_candidates.map((cand) => ({
        candidate_type: "memory",
        candidate_id: cand.id,
        action: "confirm",
      })),
    ];
    const reviewed = await apiJson(
      baseUrl,
      USER_1,
      `/records/${state.recordId}/review`,
      {
        method: "PATCH",
        body: { decisions },
      },
    );
    assert.equal(reviewed.status, 200, JSON.stringify(reviewed.body));

    // Drive check (month and condition projections)
    const driveMonth = await apiJson(baseUrl, USER_1, "/drive?group_by=month");
    assert.equal(driveMonth.status, 200, JSON.stringify(driveMonth.body));
    assert.ok(
      driveMonth.body.groups.some((group) =>
        group.items.some((item) => item.ingestion_id === state.ingestionId),
      ),
      "Report should appear in Drive month projection",
    );

    const driveCondition = await apiJson(
      baseUrl,
      USER_1,
      "/drive?group_by=condition",
    );
    assert.equal(driveCondition.status, 200, JSON.stringify(driveCondition.body));
    assert.ok(
      driveCondition.body.groups.some(
        (group) =>
          group.key === "uncategorized" &&
          group.items.some((item) => item.ingestion_id === state.ingestionId),
      ),
      "MockExtractor report without confirmed document condition should appear in Drive uncategorized group",
    );

    // Correct an observation
    state.observationId = extraction.body.observations[0].id;
    const corrected = await apiJson(
      baseUrl,
      USER_1,
      `/observations/${state.observationId}`,
      {
        method: "PATCH",
        body: {
          action: "correct",
          value: { value: 13.4 },
          unit: "g/dL",
        },
      },
    );
    assert.equal(corrected.status, 200, JSON.stringify(corrected.body));
    assert.equal(corrected.body.corrected_value.value, 13.4);

    // Verify trusted memory contains both attested and reviewed facts
    const memory = await apiJson(
      baseUrl,
      USER_1,
      `/profiles/${state.selfProfileId}/memory`,
    );
    assert.equal(memory.status, 200, JSON.stringify(memory.body));
    assert.ok(
      memory.body.facts.some((fact) =>
        fact.title.toLowerCase().includes("hypothyroidism"),
      ),
    );
    assert.ok(
      memory.body.facts.some((fact) =>
        fact.title.toLowerCase().includes("metformin"),
      ),
    );

    // Grounded Chat
    const conv = await apiJson(
      baseUrl,
      USER_1,
      `/profiles/${state.selfProfileId}/conversations`,
      {
        method: "POST",
        body: { title: "Lab follow-up" },
      },
    );
    assert.equal(conv.status, 201, JSON.stringify(conv.body));
    state.conversationId = conv.body.id;

    const msg = await apiJson(
      baseUrl,
      USER_1,
      `/conversations/${state.conversationId}/messages`,
      {
        method: "POST",
        body: {
          content: "What is my latest hemoglobin and am I taking Metformin?",
          use_external_retrieval: false,
        },
      },
    );
    assert.equal(msg.status, 201, JSON.stringify(msg.body));
    assert.equal(msg.body.assistant_message.status, "completed");
    assert.ok(
      msg.body.assistant_message.personal_citations.length > 0,
      "Expected grounded personal citations in Chat answer",
    );
  });

  it("4. enforces two-account isolation across profiles, feed, drive, records, observations, conversations, and downloads", async () => {
    // Account 2 starts with empty lists
    const profiles2 = await apiJson(baseUrl, USER_2, "/profiles");
    assert.equal(profiles2.status, 200);
    assert.deepEqual(profiles2.body, []);

    const feed2 = await apiJson(baseUrl, USER_2, "/feed?order=upload_date");
    assert.equal(feed2.status, 200);
    assert.deepEqual(feed2.body.items, []);

    const drive2 = await apiJson(baseUrl, USER_2, "/drive?group_by=month");
    assert.equal(drive2.status, 200);
    assert.deepEqual(drive2.body.groups, []);

    // Account 2 cannot read Account 1's resources by ID (all 404)
    const checks = [
      ["GET", `/profiles/${state.selfProfileId}/memory`],
      ["GET", `/profiles/${state.selfProfileId}/observations`],
      ["GET", `/ingestions/${state.ingestionId}/extraction`],
      ["GET", `/records/${state.recordId}/extraction`],
      [
        "PATCH",
        `/observations/${state.observationId}`,
        { action: "exclude" },
      ],
      ["GET", `/conversations/${state.conversationId}`],
      [
        "GET",
        `/ingestions/${state.ingestionId}/parts/${state.partId}/download`,
      ],
    ];

    for (const [method, endpoint, body] of checks) {
      const res = await apiJson(baseUrl, USER_2, endpoint, { method, body });
      assert.equal(
        res.status,
        404,
        `Account 2 should get 404 for ${method} ${endpoint}, got ${res.status}`,
      );
    }
  });

  it("5. renames, downloads, and deletes the report, verifying immediate disappearance and tombstoned Chat citation", async () => {
    // Rename
    const renamed = await apiJson(
      baseUrl,
      USER_1,
      `/ingestions/${state.ingestionId}/rename`,
      {
        method: "PATCH",
        body: { display_filename: "Asha Renamed Lab.pdf" },
      },
    );
    assert.equal(renamed.status, 200, JSON.stringify(renamed.body));
    assert.equal(renamed.body.display_filename, "Asha Renamed Lab.pdf");

    // Private download
    const downloadRes = await fetch(
      `${baseUrl}/ingestions/${state.ingestionId}/parts/${state.partId}/download`,
      {
        headers: { Authorization: `Bearer ${USER_1}` },
      },
    );
    assert.equal(downloadRes.status, 200);
    const downloadedBytes = Buffer.from(await downloadRes.arrayBuffer());
    assert.ok(
      downloadedBytes.subarray(0, 5).toString("latin1") === "%PDF-",
      "Downloaded bytes should be the stored PDF",
    );

    // Delete report
    const deleted = await apiJson(
      baseUrl,
      USER_1,
      `/ingestions/${state.ingestionId}`,
      { method: "DELETE" },
    );
    assert.equal(deleted.status, 200, JSON.stringify(deleted.body));

    // Immediately absent from Feed and Drive
    const feedAfter = await apiJson(baseUrl, USER_1, "/feed?order=upload_date");
    assert.equal(feedAfter.status, 200);
    assert.equal(
      feedAfter.body.items.some((item) => item.id === state.ingestionId),
      false,
    );

    const driveAfter = await apiJson(baseUrl, USER_1, "/drive?group_by=month");
    assert.equal(driveAfter.status, 200);
    assert.equal(
      driveAfter.body.groups.some((group) =>
        group.items.some((item) => item.ingestion_id === state.ingestionId),
      ),
      false,
    );

    // Download is now denied (404)
    const downloadAfter = await fetch(
      `${baseUrl}/ingestions/${state.ingestionId}/parts/${state.partId}/download`,
      {
        headers: { Authorization: `Bearer ${USER_1}` },
      },
    );
    assert.equal(downloadAfter.status, 404);

    // Chat citations referencing the deleted report are tombstoned
    const convAfter = await apiJson(
      baseUrl,
      USER_1,
      `/conversations/${state.conversationId}`,
    );
    assert.equal(convAfter.status, 200, JSON.stringify(convAfter.body));
    const assistantMsg = convAfter.body.messages.find(
      (m) => m.role === "assistant",
    );
    assert.ok(assistantMsg);
    const reportCitations = assistantMsg.personal_citations.filter(
      (c) => c.source_available === false,
    );
    assert.ok(
      reportCitations.length > 0,
      `Expected tombstoned citation after report delete, got: ${JSON.stringify(assistantMsg.personal_citations)}`,
    );
  });
});
