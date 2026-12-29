import { useEffect, useState } from "react";
import {
  Badge,
  Button,
  Input,
} from "@dev-mainsequence/command-center-sdk/controls";
import { ApplicationCard as Card } from "@dev-mainsequence/command-center-sdk/layout";
import type { Props } from "./App";
import type { Page, Row } from "./api";

const defaults: Record<string, { key: string; config: Row }> = {
  "provider-bindings": {
    key: "native",
    config: {
      provider: "",
      model: "",
      credential_uid: "",
      mode: "native_pdf",
      region: "",
      retention_approved: false,
      qualified: false,
    },
  },
  profiles: {
    key: "purchase-documents",
    config: {
      template: "purchase",
      fields: ["document_number", "currency", "subtotal", "tax", "total"],
    },
  },
  policies: {
    key: "purchases",
    config: {
      profiles: ["purchase-documents@v1"],
      binding: "native@1",
      purposes: ["purchase-review"],
      region: "",
      full_document: true,
      media: ["application/pdf"],
      max_bytes: 16777216,
      max_pages: 100,
      calls_per_day: 100,
      result_ttl: 86400,
    },
  },
};
const json = (v: unknown) => JSON.stringify(v, null, 2);
export function Settings({ api, access, go, refresh }: Props) {
  const [type, category] = useState("provider-bindings");
  const [rows, list] = useState<Row[]>([]);
  const [chosen, select] = useState<Row>();
  const [name, rename] = useState(defaults[type].key);
  const [draft, edit] = useState(json(defaults[type].config));
  const [preview, sample] = useState("");
  const [notice, inform] = useState("");
  const [issue, fail] = useState("");
  const [revision, load] = useState(0);
  const [busy, wait] = useState(false);
  const [compare, against] = useState("");
  const editable = access.roles.includes("configure");
  const publish = access.roles.includes("publish");
  const open = (!chosen || chosen.state === "draft") && editable;
  const path = type + "/" + (chosen ? chosen.uid + "/" : "");
  function choose(row?: Row) {
    select(row);
    rename(row ? row.ref.split("@")[0] : defaults[type].key);
    edit(json(row?.config || defaults[type].config));
    against("");
    fail("");
    inform("");
    if (type === "policies" && row)
      sample(
        json({
          purpose: row.config.purposes[0],
          profile: row.config.profiles[0],
          version_uid: "",
          fields: access.profiles[row.config.profiles[0]]?.fields || [],
        }),
      );
  }
  useEffect(() => {
    let active = true;
    async function read() {
      const all: Row[] = [];
      let cursor: string | null = null;
      do {
        const page: Page = await api.get(
          type + "/?limit=200" + (cursor ? "&cursor=" + cursor : ""),
        );
        all.push(...page.items);
        cursor = page.next_cursor;
      } while (active && cursor);
      if (active) {
        list(all.reverse());
        choose(all[0]);
      }
    }
    read().catch((e) => {
      if (active) fail(e.message);
    });
    return () => {
      active = false;
    };
  }, [api, type, revision]);
  async function act(action: string) {
    wait(true);
    fail("");
    inform("");
    try {
      const data =
        action === "create"
          ? { key: name, config: JSON.parse(draft) }
          : action === "edit"
            ? { config: JSON.parse(draft) }
            : action === "preview"
              ? { ...JSON.parse(preview), policy: chosen?.ref }
              : {};
      const updated = await api.write(
        path + (["create", "edit"].includes(action) ? "" : action + "/"),
        data,
        chosen?.revision,
        action === "edit" ? "PATCH" : "POST",
      );
      if (action === "preview") {
        if (access.roles.includes("read")) go("Extractions", updated.run_uid);
        else inform("Queued " + updated.run_uid);
      } else if (action === "check")
        inform(
          updated.available
            ? "Model and credential are available. No inference was sent."
            : "Binding unavailable in the catalog.",
        );
      else {
        list([updated, ...rows.filter((row) => row.uid !== updated.uid)]);
        choose(updated);
        refresh();
        inform(updated.ref + " · " + updated.state);
      }
    } catch (e) {
      fail(
        e instanceof SyntaxError
          ? "Check the JSON syntax."
          : (e as Error).message,
      );
    } finally {
      wait(false);
    }
  }
  const old = rows.find((row) => row.uid === compare);
  return (
    <>
      <div className="row">
        <h2>Configuration</h2>
        <Button
          variant="outline"
          disabled={busy}
          onClick={() => load(revision + 1)}
        >
          Refresh
        </Button>
      </div>
      <div className="settings">
        <section>
          <Card>
            <label>
              Collection
              <select
                disabled={busy}
                value={type}
                onChange={(e) => {
                  category(e.target.value);
                  list([]);
                  select(undefined);
                }}
              >
                {Object.keys(defaults).map((t) => (
                  <option key={t} value={t}>
                    {t.replace("-", " ")}
                  </option>
                ))}
              </select>
            </label>
            {editable && (
              <Button
                variant="outline"
                disabled={busy}
                onClick={() => choose()}
              >
                + New draft
              </Button>
            )}
            <div className="revisions">
              {rows.map((row) => (
                <Button
                  variant={row.uid === chosen?.uid ? "secondary" : "ghost"}
                  key={row.uid}
                  disabled={busy}
                  onClick={() => choose(row)}
                >
                  {row.ref} <Badge>{row.state}</Badge>
                </Button>
              ))}
            </div>
          </Card>
        </section>
        <Card>
          <fieldset disabled={busy}>
            {chosen ? (
              <div className="row">
                <h3>{chosen.ref}</h3>
                <Badge>{chosen.state}</Badge>
                {editable && (
                  <Button
                    variant="outline"
                    onClick={() => {
                      select(undefined);
                      against("");
                    }}
                  >
                    Copy to new revision
                  </Button>
                )}
              </div>
            ) : (
              <label>
                Revision key
                <Input
                  disabled={!editable}
                  value={name}
                  onChange={(e) => rename(e.target.value)}
                />
              </label>
            )}
            <label>
              Configuration JSON
              <textarea
                rows={14}
                readOnly={!open}
                spellCheck={false}
                value={draft}
                onChange={(e) => edit(e.target.value)}
              />
            </label>
            {type === "provider-bindings" && (
              <p>
                Use the platform credential UID only. Confirm qualification and
                retention after verifying the selected model and region.
              </p>
            )}
            <div className="row">
              {open && (
                <Button
                  variant="primary"
                  onClick={() => act(chosen ? "edit" : "create")}
                >
                  Save draft
                </Button>
              )}
              {chosen && editable && type === "provider-bindings" && (
                <Button onClick={() => act("check")}>
                  Check saved binding
                </Button>
              )}
              {chosen && publish && (
                <>
                  {chosen.state === "draft" && (
                    <Button
                      disabled={draft !== json(chosen.config)}
                      onClick={() => act("publish")}
                    >
                      Publish
                    </Button>
                  )}
                  {chosen.state === "published" && (
                    <Button onClick={() => act("disable")}>Disable</Button>
                  )}
                  {chosen.state !== "revoked" && (
                    <Button
                      variant="danger"
                      onClick={() => {
                        if (
                          window.confirm(
                            "Revoke " + chosen.ref + " and stop pending use?",
                          )
                        )
                          act("revoke");
                      }}
                    >
                      Revoke
                    </Button>
                  )}
                </>
              )}
            </div>
            {issue && <p role="alert">{issue}</p>}
            {notice && <p role="status">{notice}</p>}
            {chosen && (
              <label>
                Compare saved version with
                <select
                  value={compare}
                  onChange={(e) => against(e.target.value)}
                >
                  <option value="">Select a revision</option>
                  {rows
                    .filter((r) => r.uid !== chosen.uid)
                    .map((r) => (
                      <option key={r.uid} value={r.uid}>
                        {r.ref}
                      </option>
                    ))}
                </select>
              </label>
            )}
            {old && chosen && (
              <pre>
                {Object.keys({ ...old.config, ...chosen.config })
                  .filter((k) => json(old.config[k]) !== json(chosen.config[k]))
                  .map(
                    (k) =>
                      k +
                      "\n− " +
                      json(old.config[k]) +
                      "\n+ " +
                      json(chosen.config[k]),
                  )
                  .join("\n") || "No differences"}
              </pre>
            )}
            {type === "policies" &&
              chosen?.state === "draft" &&
              access.roles.includes("preview") &&
              access.roles.includes("submit") && (
                <>
                  <label>
                    Preview saved policy on a version
                    <textarea
                      rows={8}
                      spellCheck={false}
                      value={preview}
                      onChange={(e) => sample(e.target.value)}
                    />
                  </label>
                  <Button
                    disabled={draft !== json(chosen.config)}
                    onClick={() => act("preview")}
                  >
                    Queue preview using provider quota
                  </Button>
                </>
              )}
          </fieldset>
        </Card>
      </div>
    </>
  );
}
