// The approvals page of a Honeyguide service: the requests waiting for the person signed in,
// each with the exact change, and buttons to approve or reject it.
//
// Everything a request holds is shown as text (textContent), never as markup: summaries,
// reasons and values can come from records and from the agent.
"use strict";

(() => {
  const STORED_KEY = "honeyguide.inbox.key";
  const REFRESH_SECONDS = 20;
  // The service's root, wherever it is served: this script is at <root>/inbox/app.js.
  const root = new URL("../", new URL(".", document.currentScript.src));

  const state = {
    key: sessionStorage.getItem(STORED_KEY) || "",
    me: null,
    cards: new Map(),
    timer: 0,
    refreshing: false,
    noticeTimer: 0,
  };

  const $ = (id) => document.getElementById(id);

  class ApiError extends Error {
    constructor(status, message) {
      super(message);
      this.status = status;
    }
  }

  async function api(path, { method = "GET", body } = {}) {
    const headers = { accept: "application/json" };
    if (state.key) headers.authorization = `Bearer ${state.key}`;
    if (body !== undefined) headers["content-type"] = "application/json";
    let response;
    try {
      response = await fetch(new URL(path, root), {
        method,
        headers,
        body: body === undefined ? undefined : JSON.stringify(body),
        cache: "no-store",
        credentials: "same-origin",
      });
    } catch {
      throw new ApiError(0, "The service cannot be reached. Check the connection and try again.");
    }
    let answer = null;
    try {
      answer = await response.json();
    } catch {
      answer = null;
    }
    if (!response.ok) {
      const message = answer && answer.error && answer.error.message;
      throw new ApiError(response.status, message ? sentence(message) : `The service answered ${response.status}.`);
    }
    return answer;
  }

  function sentence(text) {
    const trimmed = String(text).trim();
    const capital = trimmed.charAt(0).toUpperCase() + trimmed.slice(1);
    return /[.!?]$/.test(capital) ? capital : `${capital}.`;
  }

  // -- building the page ----------------------------------------------------------------------

  function el(tag, props = {}, ...children) {
    const node = document.createElement(tag);
    for (const [name, value] of Object.entries(props)) {
      if (value === undefined || value === null || value === false) continue;
      if (name === "className") node.className = value;
      else if (name === "text") node.textContent = value;
      else node.setAttribute(name, value === true ? "" : String(value));
    }
    for (const child of children.flat(2)) {
      if (child === undefined || child === null || child === false) continue;
      node.append(child instanceof Node ? child : document.createTextNode(String(child)));
    }
    return node;
  }

  function shown(value) {
    if (value === null || value === undefined || value === "") return "(empty)";
    if (typeof value === "string") return value;
    return JSON.stringify(value, null, 2);
  }

  function when(seconds) {
    return new Date(seconds * 1000).toLocaleString(undefined, { dateStyle: "medium", timeStyle: "short" });
  }

  function fact(name, value) {
    return el("div", {}, el("dt", { text: name }), el("dd", { text: value }));
  }

  function change(diff) {
    if (diff.operation !== "several") return write(diff, ` in ${diff.connector}`);
    const heading = el(
      "p",
      { className: "target" },
      el("strong", { text: `${diff.parts.length} writes` }),
      ` in ${diff.connector}, made in this order`,
    );
    const items = diff.parts.map((part) => el("li", {}, write(part, "")));
    return [heading, el("ol", { className: "writes" }, items)];
  }

  function write(diff, where) {
    const verb = { update: "Update", create: "Create", call: "Call", delete: "Delete" }[diff.operation] || diff.operation;
    const target = diff.record_id ? `${diff.object_type} ${diff.record_id}` : diff.object_type;
    const removal = diff.operation === "delete";
    const update = diff.operation === "update";
    let note = "";
    if (removal && diff.record_version === null) note = " (already gone)";
    else if (update && !diff.changes.length) note = " (already holds these values)";
    const heading = el("p", { className: "target" }, el("strong", { text: `${verb} ${target}` }), `${where}${note}`);
    if (!diff.changes.length) return [heading];
    const head = el(
      "tr",
      {},
      el("th", { scope: "col", text: "Field" }),
      update || removal ? el("th", { scope: "col", text: removal ? "Now (deleted)" : "Now" }) : null,
      removal ? null : el("th", { scope: "col", text: update ? "After" : "Value" }),
    );
    const rows = diff.changes.map((item) =>
      el(
        "tr",
        {},
        el("th", { scope: "row", text: item.field }),
        update || removal ? el("td", { className: "before" }, el("code", { text: shown(item.before) })) : null,
        removal ? null : el("td", { className: "after" }, el("code", { text: shown(item.after) })),
      ),
    );
    return [heading, el("div", { className: "scroll" }, el("table", { className: "diff" }, el("thead", {}, head), el("tbody", {}, rows)))];
  }

  function card(request) {
    const approvals = request.decisions.filter((vote) => vote.decision === "approve").length;
    const votes = request.decisions.map((vote) =>
      el("li", { text: `${vote.decision === "approve" ? "Approved" : "Rejected"} by ${vote.approver}${vote.comment ? `: ${vote.comment}` : ""}` }),
    );
    const title = request.summary || request.action;
    const comment = el("textarea", { rows: 2, maxlength: 2000, placeholder: "Comment (optional)", "aria-label": `Comment on ${title}` });
    const message = el("p", { className: "message", role: "status" });
    const approve = el("button", { type: "button", className: "approve", text: "Approve" });
    const reject = el("button", { type: "button", className: "reject", text: "Reject" });

    async function decide(decision) {
      approve.disabled = true;
      reject.disabled = true;
      message.className = "message";
      message.textContent = decision === "approve" ? "Approving…" : "Rejecting…";
      try {
        const decided = await api(`v1/approvals/${encodeURIComponent(request.approval_id)}/${decision}`, {
          method: "POST",
          body: { diff_hash: request.diff_hash, comment: comment.value.trim() },
        });
        if (decided.status === "pending") {
          const more = decided.remaining === 1 ? "1 more approval is needed" : `${decided.remaining} more approvals are needed`;
          notify(`Your approval of “${title}” is recorded; ${more}.`);
        } else {
          notify(`${decided.status === "approved" ? "Approved" : "Rejected"}: ${title}`);
        }
        await refresh();
      } catch (error) {
        if (error.status === 401) {
          signedOut("Your key is no longer accepted. Sign in again.");
          return;
        }
        message.className = "message error";
        message.textContent = error.message;
        approve.disabled = false;
        reject.disabled = false;
        if (error.status === 404 || error.status === 409) await refresh();
      }
    }

    approve.addEventListener("click", () => decide("approve"));
    reject.addEventListener("click", () => decide("reject"));

    return el(
      "li",
      { className: `request risk-${request.risk}` },
      el("header", {}, el("h2", { text: title }), el("span", { className: "risk", text: `${request.risk} risk` })),
      el(
        "dl",
        { className: "facts" },
        fact("Action", request.action),
        fact("Run", request.run_id || "none"),
        fact("Approvals", `${approvals} of ${request.required}`),
        request.expires_at ? fact("Decide by", when(request.expires_at)) : null,
        fact("Asked", when(request.requested_at)),
      ),
      request.reasons.length
        ? el("section", {}, el("h3", { text: "Why a person decides" }), el("ul", {}, request.reasons.map((reason) => el("li", { text: reason }))))
        : null,
      el("section", {}, el("h3", { text: "The change" }), change(request.diff)),
      request.rationale
        ? el("section", { className: "rationale" }, el("h3", { text: "The agent's reason (not checked)" }), el("p", { text: request.rationale }))
        : null,
      votes.length ? el("section", {}, el("h3", { text: "Decisions so far" }), el("ul", {}, votes)) : null,
      el("footer", {}, comment, el("div", { className: "buttons" }, approve, reject), message),
    );
  }

  // A card is rebuilt only when its request changed, so a comment being typed survives a refresh.
  function signature(request) {
    return JSON.stringify([request.status, request.diff_hash, request.decisions.length, request.expires_at]);
  }

  function render(requests) {
    const list = $("requests");
    const seen = new Set();
    let previous = null;
    for (const request of requests) {
      seen.add(request.approval_id);
      let entry = state.cards.get(request.approval_id);
      const current = signature(request);
      if (!entry || entry.signature !== current) {
        const node = card(request);
        if (entry) {
          const typed = entry.node.querySelector("textarea").value;
          node.querySelector("textarea").value = typed;
          entry.node.replaceWith(node);
        }
        entry = { node, signature: current };
        state.cards.set(request.approval_id, entry);
      }
      const expected = previous ? previous.nextSibling : list.firstChild;
      if (expected !== entry.node) list.insertBefore(entry.node, expected);
      previous = entry.node;
    }
    for (const [id, entry] of state.cards) {
      if (!seen.has(id)) {
        entry.node.remove();
        state.cards.delete(id);
      }
    }
    $("empty").hidden = requests.length > 0;
    $("count").textContent =
      requests.length === 0 ? "" : requests.length === 1 ? "1 request is waiting for you" : `${requests.length} requests are waiting for you`;
    document.title = requests.length ? `(${requests.length}) Approvals · Honeyguide` : "Approvals · Honeyguide";
  }

  async function refresh() {
    if (state.refreshing || !state.me) return;
    state.refreshing = true;
    try {
      const answer = await api("v1/approvals/inbox");
      render(answer.approvals);
      $("updated").textContent = `Updated ${new Date().toLocaleTimeString(undefined, { timeStyle: "short" })}`;
    } catch (error) {
      if (error.status === 401) {
        signedOut("Your key is no longer accepted. Sign in again.");
        return;
      }
      notify(error.message, true);
    } finally {
      state.refreshing = false;
    }
  }

  function notify(text, problem = false) {
    const notice = $("notice");
    notice.textContent = text;
    notice.className = problem ? "error" : "done";
    clearTimeout(state.noticeTimer);
    state.noticeTimer = setTimeout(() => {
      notice.textContent = "";
      notice.className = "";
    }, 8000);
  }

  // -- signing in -----------------------------------------------------------------------------

  async function signIn() {
    const hadKey = Boolean(state.key);
    try {
      state.me = await api("v1/me");
    } catch (error) {
      signedOut(error.status === 401 ? (hadKey ? "That key is not accepted." : "") : error.message);
      return false;
    }
    $("who").textContent = `${state.me.principal.id} · ${state.me.tenant}`;
    // Without a key, a proxy in front of the service signed the person in.
    $("sign-out").hidden = !hadKey;
    $("sign-in").hidden = true;
    $("inbox").hidden = false;
    await refresh();
    clearInterval(state.timer);
    state.timer = setInterval(() => {
      if (!document.hidden) refresh();
    }, REFRESH_SECONDS * 1000);
    return true;
  }

  function signedOut(message) {
    clearInterval(state.timer);
    state.key = "";
    state.me = null;
    sessionStorage.removeItem(STORED_KEY);
    for (const entry of state.cards.values()) entry.node.remove();
    state.cards.clear();
    $("inbox").hidden = true;
    $("sign-in").hidden = false;
    $("sign-out").hidden = true;
    $("who").textContent = "";
    $("sign-in-error").textContent = message;
    document.title = "Approvals · Honeyguide";
    $("key").focus();
  }

  $("key-form").addEventListener("submit", async (event) => {
    event.preventDefault();
    const typed = $("key").value.trim();
    if (!typed) return;
    state.key = typed;
    if (await signIn()) {
      sessionStorage.setItem(STORED_KEY, typed);
      $("key").value = "";
      $("sign-in-error").textContent = "";
    }
  });
  $("sign-out").addEventListener("click", () => signedOut(""));
  $("refresh").addEventListener("click", () => refresh());
  document.addEventListener("visibilitychange", () => {
    if (!document.hidden) refresh();
  });

  signIn();
})();
