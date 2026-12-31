import { useEffect, useRef, useState, type FormEvent } from "react";
import {
  Badge,
  Button,
  Input,
} from "@dev-mainsequence/command-center-sdk/controls";
import {
  ApplicationCard as Card,
  ApplicationPage,
} from "@dev-mainsequence/command-center-sdk/layout";
import {
  Client,
  connect,
  local,
  type Row,
  type Page,
  type Access,
} from "./api";
import { Settings } from "./Settings";

export type Navigate = (screen: string, id?: string) => void;
export type Props = {
  api: Client;
  access: Access;
  go: Navigate;
  refresh: () => void;
};
const label = (s: string) => s.replaceAll("_", " ");
const terminal = [
  "completed",
  "failed",
  "cancelled",
  "needs_review",
  "expired",
  "partial",
];
const date = (v: number) =>
  new Date(v / 1000).toLocaleString(document.documentElement.lang, {
    dateStyle: "medium",
    timeStyle: "short",
  });
const error = (e: unknown) =>
  e instanceof Error ? e.message : "Request failed";
function State({ value }: { value: string }) {
  return (
    <Badge
      variant={
        value === "completed"
          ? "success"
          : value === "failed"
            ? "danger"
            : value === "needs_review" || value === "partial"
              ? "warning"
              : "neutral"
      }
    >
      {label(value)}
    </Badge>
  );
}

export default function App() {
  const [api, set] = useState<Client>();
  const [message, status] = useState("Waiting for Command Center…");
  useEffect(
    () =>
      connect((client) => {
        status("");
        set(client);
      }, status),
    [],
  );
  return (
    <ApplicationPage as="main" maxWidth="wide">
      <header>
        <span className="mark" aria-hidden="true">
          ▤
        </span>
        <h1>Document intelligence</h1>
        {local && <Badge>Local development</Badge>}
      </header>
      {message && <div role="status">{message}</div>}
      {api && <Workspace api={api} key={api.id} />}
    </ApplicationPage>
  );
}

function Workspace({ api }: { api: Client }) {
  const [screen, navigate] = useState("");
  const [id, select] = useState("");
  const [access, grant] = useState<Access>();
  const [issue, fail] = useState("");
  const [revision, update] = useState(0);
  const refresh = () => update((x) => x + 1);
  useEffect(() => {
    let active = true;
    api
      .get<Access>("capabilities/")
      .then((data) => {
        if (active) {
          grant(data);
          fail("");
        }
      })
      .catch((e) => {
        if (active) {
          grant(undefined);
          fail(error(e));
        }
      });
    return () => {
      active = false;
    };
  }, [api, revision]);
  if (!access)
    return issue ? (
      <div role="alert">
        {issue} <Button onClick={refresh}>Retry</Button>
      </div>
    ) : (
      <p>Loading permissions…</p>
    );
  const has = (role: string) => access.roles.includes(role);
  const tabs = [
    ...(has("read") ? ["Extractions", "Batches"] : []),
    ...(has("operate") ? ["Operations"] : []),
    ...(["configure", "publish", "preview"].some(has) ? ["Configuration"] : []),
    ...(has("submit") ? ["New extraction"] : []),
  ];
  const tab = tabs.includes(screen) ? screen : tabs[0];
  if (!tab) return <p>No actions available for this identity.</p>;
  const go: Navigate = (to, key = "") => {
    navigate(to);
    select(key);
  };
  const props = { api, access, go, refresh };
  return (
    <>
      <nav>
        {tabs.map((t) => (
          <Button
            key={t}
            variant={
              t === "New extraction"
                ? "primary"
                : t === tab
                  ? "secondary"
                  : "ghost"
            }
            aria-current={t === tab ? "page" : undefined}
            onClick={() => go(t)}
          >
            {t === "New extraction" ? "+ " : ""}
            {t}
          </Button>
        ))}
      </nav>
      {tab === "New extraction" ? (
        <Intake {...props} />
      ) : tab === "Configuration" ? (
        <Settings {...props} />
      ) : (
        <Monitor {...props} key={tab + id} tab={tab} id={id} />
      )}
    </>
  );
}

function Monitor({
  api,
  access,
  go,
  tab,
  id,
}: Props & { tab: string; id: string }) {
  const [page, set] = useState<Row>();
  const [items, listing] = useState<Page>();
  const [cursors, change] = useState([""]);
  const [issue, fail] = useState("");
  const [tick, update] = useState(0);
  const [busy, wait] = useState(false);
  const batch = tab === "Batches",
    ops = tab === "Operations";
  const path = ops
    ? "operations/summary/"
    : (batch ? "batches/" : "extractions/") + (id ? id + "/" : "");
  const cursor = cursors.at(-1),
    query = "?limit=25" + (cursor ? "&cursor=" + cursor : "");
  const refresh = () => update((t) => t + 1);
  useEffect(() => {
    let active = true,
      timer: number | undefined;
    const load = async () => {
      try {
        const data = await api.get(path + (id || ops ? "" : query));
        let members: Page | undefined;
        if (batch && id) {
          if (data.single_item) {
            members = { items: [data.single_item], next_cursor: null };
          } else if (data.counts && !Object.keys(data.counts).length) {
            members = { items: [], next_cursor: null };
          } else {
            members = await api.get<Page>(path + "items/" + query);
          }
        }
        if (!active) return;
        listing(members);
        set(data);
        fail("");
        if (!id || !terminal.includes(data.status))
          timer = window.setTimeout(
            load,
            id ? (data.retry_after || 5) * 1000 : 15000,
          );
      } catch (e) {
        if (active) {
          fail(error(e));
          set(undefined);
          listing(undefined);
        }
      }
    };
    load();
    return () => {
      active = false;
      window.clearTimeout(timer);
    };
  }, [api, path, query, batch, id, ops, tick]);
  async function cancel() {
    wait(true);
    try {
      await api.write(path + "cancel/");
      refresh();
    } catch (e) {
      fail(error(e));
    } finally {
      wait(false);
    }
  }
  const data = items || page;
  const single = batch && id && page?.total === 1 ? items?.items[0] : undefined;
  const resultPath =
    single?.result_url && single.run_uid
      ? "extractions/" + single.run_uid + "/"
      : page?.result_available
        ? path
        : undefined;
  return (
    <>
      <div className="row">
        <h2>{id ? (batch ? "Batch progress" : "Extraction details") : tab}</h2>
        <Button variant="outline" onClick={() => (id ? go(tab) : refresh())}>
          {id ? "Back to list" : "Refresh"}
        </Button>
        {!!id &&
          page &&
          !terminal.includes(page.status) &&
          access.roles.includes("cancel") && (
            <Button disabled={busy} variant="danger" onClick={cancel}>
              Cancel {batch ? "batch" : "run"}
            </Button>
          )}
      </div>
      {issue && <p role="alert">{issue}</p>}
      {!page && !issue && <p>Loading…</p>}
      {page && ops && (
        <>
          <div className="metrics">
            {[
              ["Tokens recorded", page.tokens],
              ["Oldest wait (seconds)", page.oldest_wait_seconds],
              ["Unresolved reservations", page.unresolved],
              ["Cleanup failures", page.failed_cleanup],
            ].map(([k, v]) => (
              <Card key={k}>
                {k}
                <strong>{v}</strong>
              </Card>
            ))}
          </div>
          <Card>
            <h3>Runs by status</h3>
            {Object.entries(page.states).map(([k, n]) => (
              <p key={k}>
                <State value={k} /> {String(n)}
              </p>
            ))}
            {Object.keys(page.states).length === 0 && "No runs recorded"}
          </Card>
        </>
      )}
      {page && id && (
        <Card>
          <div className="row">
            <State value={page.status} />
            <code>{id}</code>
            <span>{date(page.created)}</span>
          </div>
          {batch ? (
            <>
              <p>
                {page.finished} of {page.total ?? "unknown"} finished ·{" "}
                {page.published != null && `${page.published} published · `}
                {label(page.coverage)} coverage
              </p>
              <progress
                value={page.total ? page.finished : undefined}
                max={page.total || 1}
              />
              <p>
                Job run{" "}
                <code>
                  {page.job_run_uid ||
                    (local ? "Local worker" : "Awaiting confirmation")}
                </code>
              </p>
              <p>
                Results <code>{page.results_url}</code>
              </p>
            </>
          ) : (
            <>
              <p>
                {page.profile} · {page.policy} · {label(page.stage)} ·{" "}
                {page.attempt_count}{" "}
                {page.attempt_count === 1 ? "attempt" : "attempts"}
              </p>
              <p>
                Version <code>{page.version_uid}</code>
              </p>
              <Button
                variant="outline"
                onClick={() => go("Batches", page.batch_uid)}
              >
                View batch
              </Button>
              {page.warning_codes.map((w: string) => (
                <Badge key={w} variant="warning">
                  {label(w)}
                </Badge>
              ))}
            </>
          )}
          {page.error_code && <p role="alert">{label(page.error_code)}</p>}
        </Card>
      )}
      {resultPath && (
        <Result
          key={resultPath}
          api={api}
          path={resultPath}
          evidence={access.roles.includes("evidence")}
        />
      )}
      {data?.items && (
        <Card contentPadding="none">
          {!data.items.length ? (
            <div className="empty">
              <h3>
                {id
                  ? "Waiting for documents"
                  : "No " + tab.toLowerCase() + " yet"}
              </h3>
              {!id && (
                <p>Submit a document or a batch to track its progress here.</p>
              )}
            </div>
          ) : (
            <div className="scroll">
              <table>
                <thead>
                  <tr>
                    <th>{id ? "Item" : "Submitted"}</th>
                    <th>Status</th>
                    <th>{id ? "Run" : batch ? "Documents" : "Profile"}</th>
                    <th>{id ? "Issue" : batch ? "Coverage" : "Stage"}</th>
                    <th></th>
                  </tr>
                </thead>
                <tbody>
                  {data.items.map((row: Row) => {
                    const uid = id
                      ? row.item_uid
                      : batch
                        ? row.batch_uid
                        : row.run_uid;
                    return (
                      <tr key={uid}>
                        <td>
                          {id ? row.ordinal : date(row.created)}
                          <small>{uid.slice(0, 8)}</small>
                        </td>
                        <td>
                          <State value={row.status} />
                        </td>
                        <td>
                          {id
                            ? row.run_uid?.slice(0, 8) || "—"
                            : batch
                              ? (row.total ?? "Discovering")
                              : row.profile}
                        </td>
                        <td>
                          {label(
                            (id
                              ? row.error_code
                              : batch
                                ? row.coverage
                                : row.stage) || "—",
                          )}
                        </td>
                        <td>
                          {(!id || row.run_uid) && (
                            <Button
                              variant="outline"
                              size="small"
                              onClick={() =>
                                go(
                                  id ? "Extractions" : tab,
                                  id ? row.run_uid : uid,
                                )
                              }
                            >
                              Open
                            </Button>
                          )}
                        </td>
                      </tr>
                    );
                  })}
                </tbody>
              </table>
            </div>
          )}
          {(cursors.length > 1 || data.next_cursor) && (
            <div className="row paging">
              <Button
                disabled={cursors.length === 1}
                onClick={() => change(cursors.slice(0, -1))}
              >
                Previous
              </Button>
              <Button
                disabled={!data.next_cursor}
                onClick={() => change([...cursors, data.next_cursor])}
              >
                Next
              </Button>
            </div>
          )}
        </Card>
      )}
    </>
  );
}

function Result({
  api,
  path,
  evidence,
}: {
  api: Client;
  path: string;
  evidence: boolean;
}) {
  const [result, set] = useState<import("./api").PrivateResult>();
  const [issue, fail] = useState("");
  const [clip, show] = useState<{
    image?: string;
    text?: string;
    page: number;
  }>();
  const generation = useRef(0);
  useEffect(
    () => () => {
      if (clip?.image) URL.revokeObjectURL(clip.image);
    },
    [clip],
  );
  useEffect(
    () => () => {
      generation.current++;
    },
    [],
  );
  async function view(c: Row) {
    const sequence = ++generation.current;
    show(undefined);
    fail("");
    try {
      const response = await api.fetch(
        path + "evidence/" + c.citation_uid + "/",
      );
      const image = response.headers.get("content-type") === "image/png";
      const data = await response.blob();
      const text = image ? undefined : await data.text();
      if (sequence === generation.current)
        show({
          page: c.page,
          image: image ? URL.createObjectURL(data) : undefined,
          text,
        });
    } catch (e) {
      if (sequence === generation.current) fail(error(e));
    }
  }
  const links = (v: Row) =>
    v.citations.map((c: Row) =>
      evidence ? (
        <Button
          size="small"
          variant="outline"
          key={c.citation_uid}
          onClick={() => view(c)}
        >
          Page {c.page}
        </Button>
      ) : (
        <span key={c.citation_uid}>Page {c.page}</span>
      ),
    );
  const facts = (fields: Record<string, Row>) => (
    <dl>
      {Object.entries(fields).map(([key, v]) => (
        <div key={key}>
          <dt>{label(key)}</dt>
          <dd>{v.value}</dd>
          <dd>{links(v)}</dd>
        </div>
      ))}
    </dl>
  );
  return (
    <section className="stack">
      <div className="row">
        <h2>Private result</h2>
        <Button
          variant="outline"
          onClick={async () => {
            generation.current++;
            show(undefined);
            fail("");
            if (result) set(undefined);
            else
              try {
                set(
                  await api.get<import("./api").PrivateResult>(
                    path + "result/",
                  ),
                );
              } catch (e) {
                fail(error(e));
              }
          }}
        >
          {result ? "Hide result" : "View result"}
        </Button>
      </div>
      {issue && <p role="alert">{issue}</p>}
      {clip && (
        <aside role="region" aria-label="Source evidence">
          <div className="row">
            <h3>Evidence · Page {clip.page}</h3>
            <Button onClick={() => show(undefined)}>Close</Button>
          </div>
          {clip.image ? (
            <img src={clip.image} alt="Cited region" />
          ) : (
            <pre>{clip.text}</pre>
          )}
        </aside>
      )}
      {result?.segments?.map((s: Row) => (
        <Card key={s.segment_id}>
          <div className="row">
            <h3>{label(s.classification)}</h3>
            {links(s)}
          </div>
          {facts(s.fields)}
          {s.line_items.map((line: Row, i: number) => (
            <section key={i}>
              <h4>Line {i + 1}</h4>
              {facts(line)}
            </section>
          ))}
        </Card>
      ))}
    </section>
  );
}

function Intake({ api, access, go }: Props) {
  const [mode, choose] = useState("Upload");
  const [policy, setPolicy] = useState(0);
  const [profile, setProfile] = useState("");
  const [issue, fail] = useState("");
  const [busy, wait] = useState(false);
  const [receipt, save] = useState<Row>();
  const key = useRef(crypto.randomUUID());
  const selected = access.policies[policy];
  if (!selected)
    return (
      <Card>
        <h2>New extraction</h2>
        <p>
          No published policy covers your permitted purposes. A publisher can
          enable one in Configuration.
        </p>
      </Card>
    );
  const ref = profile || selected.profiles[0];
  const modes = [
    "Upload",
    "Existing versions",
    ...(access.inputs.includes("artifact_prefix") ? ["Artifact folder"] : []),
  ];
  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const form = new FormData(event.currentTarget);
    const field = (k: string) => String(form.get(k)).trim();
    const spec = {
      profile: ref,
      policy: selected.ref,
      purpose: field("purpose"),
      fields: form.getAll("field"),
    };
    wait(true);
    fail("");
    try {
      if (!spec.fields.length) throw Error("Select at least one field.");
      let result: Row;
      const idem = key.current;
      if (mode === "Upload") {
        const file = form.get("file") as File;
        if (
          !file.size ||
          file.size > selected.max_bytes ||
          !selected.media.some((media) => media === file.type)
        )
          throw Error("File size or type falls outside the policy.");
        const bytes = await crypto.subtle.digest(
          "SHA-256",
          await file.arrayBuffer(),
        );
        const digest = Array.from(new Uint8Array(bytes), (b) =>
          b.toString(16).padStart(2, "0"),
        ).join("");
        const doc = await api.write(
          "documents/",
          { external_key: field("external") },
          undefined,
          "POST",
          idem,
        );
        const parts = new FormData();
        parts.append(
          "metadata",
          JSON.stringify({
            input: { kind: "upload" },
            source_revision: field("revision"),
            expected_head_revision: doc.head_revision,
            media_type: file.type,
            byte_length: file.size,
            content_sha256: digest,
            extraction: spec,
          }),
        );
        parts.append("file", file, "document");
        result = await api.write(
          "documents/" + doc.document_uid + "/versions/",
          parts,
          undefined,
          "POST",
          idem,
        );
      } else {
        const source =
          mode === "Artifact folder"
            ? {
                kind: "artifact_prefix",
                bucket_uid: field("bucket"),
                prefix: field("prefix"),
                recursive: form.has("recursive"),
              }
            : {
                kind: "manifest",
                items: field("versions")
                  .split(/[\s,]+/)
                  .map((version_uid) => ({ version_uid })),
              };
        result = await api.write(
          "batches/",
          { ...spec, source },
          undefined,
          "POST",
          idem,
        );
      }
      if (access.roles.includes("read"))
        go(
          result.run_uid ? "Extractions" : "Batches",
          result.run_uid || result.batch_uid,
        );
      else save(result);
    } catch (e) {
      fail(error(e));
    } finally {
      wait(false);
    }
  }
  if (receipt)
    return (
      <Card>
        <h2>Accepted</h2>
        <code>{receipt.status_url}</code>
      </Card>
    );
  return (
    <form
      className="stack"
      onSubmit={submit}
      onChange={() => {
        key.current = crypto.randomUUID();
      }}
    >
      <h2>New extraction</h2>
      <div className="columns">
        <Card>
          <fieldset disabled={busy}>
            <h3>Source</h3>
            <label>
              Input
              <select value={mode} onChange={(e) => choose(e.target.value)}>
                {modes.map((m) => (
                  <option key={m}>{m}</option>
                ))}
              </select>
            </label>
            {mode === "Upload" ? (
              <>
                <label>
                  Document key
                  <Input
                    name="external"
                    required
                    placeholder="Opaque identifier"
                  />
                </label>
                <label>
                  Source revision
                  <Input name="revision" required placeholder="rev-1" />
                </label>
                <label>
                  Document
                  <Input
                    type="file"
                    name="file"
                    accept={selected.media.join(",")}
                    required
                  />
                </label>
              </>
            ) : mode === "Existing versions" ? (
              <label>
                Version IDs, one per line
                <textarea name="versions" rows={8} required />
              </label>
            ) : (
              <>
                <label>
                  Bucket UID
                  <Input name="bucket" required />
                </label>
                <label>
                  Folder
                  <Input name="prefix" placeholder="incoming/" required />
                </label>
                <label>
                  <input type="checkbox" name="recursive" /> Include subfolders
                </label>
              </>
            )}
            <p>
              {label(selected.mode)} · Up to {selected.max_pages} pages and{" "}
              {Math.floor(selected.max_bytes / 1024)} KiB per document
            </p>
          </fieldset>
        </Card>
        <Card>
          <fieldset disabled={busy}>
            <h3>Extraction settings</h3>
            <label>
              Policy
              <select
                value={policy}
                onChange={(e) => {
                  setPolicy(Number(e.target.value));
                  setProfile("");
                }}
              >
                {access.policies.map((p, i) => (
                  <option key={p.ref} value={i}>
                    {p.ref}
                  </option>
                ))}
              </select>
            </label>
            <label>
              Purpose
              <select name="purpose">
                {selected.purposes.map((p) => (
                  <option key={p}>{p}</option>
                ))}
              </select>
            </label>
            <label>
              Profile
              <select value={ref} onChange={(e) => setProfile(e.target.value)}>
                {selected.profiles.map((p) => (
                  <option key={p}>{p}</option>
                ))}
              </select>
            </label>
            <h4>Requested fields</h4>
            <div className="options" key={ref}>
              {access.profiles[ref]?.fields.map((k) => (
                <label key={k}>
                  <input
                    type="checkbox"
                    defaultChecked
                    value={k}
                    name="field"
                  />{" "}
                  {label(k)}
                </label>
              ))}
            </div>
          </fieldset>
        </Card>
      </div>
      {issue && <p role="alert">{issue}</p>}
      <div>
        <Button variant="primary" type="submit" disabled={busy || !ref}>
          {busy ? "Submitting…" : "Queue extraction"}
        </Button>
      </div>
    </form>
  );
}
