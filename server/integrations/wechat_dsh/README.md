# WeChatAgent DSH → EnterpriseQABase (private text + image generation + image-to-image)

This directory is a **project-owned DSH plugin** that gives an authorized, private
WeChatAgent conversation a local text path into EnterpriseQABase on
`127.0.0.1:5000`.  It is deliberately narrow:

- **private chats only**;
- **explicit prefix commands only**: `查知识库`, `保存个人信息`,
  `查看个人信息`, `忘记个人信息`, `生图`, `图生图`, `生图结果`;
- ordinary text without a prefix does not call the KB, memory, image or classifier
  and continues as normal chat (with safe history reconstruction when marked);
- local answers are returned as the final assistant text and the online model is
  **not called** for that turn;
- **authorized private image generation / image-to-image only**:
  `生图：<描述>` (also ASCII colon and Chinese/English comma) submits a fixed
  AICodeWith async task.  `图生图：任务 <任务编号>，<描述>` (also `图生图：<编号>，…`)
  reuses **only** an existing completed generated image from the same credential,
  account and authorized private chat; the server validates that task's official
  result URL and passes it as `image_urls` to AICodeWith.  Both paths reply with a
  queued acknowledgement, then the backend worker polls to completion and, for the
  same still-authorized private chat/account, first downloads the validated
  official image within tight HTTPS/no-redirect/size/pixel bounds, normalizes it
  to PNG in `state/hook/outgoing-images`, and sends one native `/SendImgMsg`.
  A definitive pre-submit failure falls back to the validated official HTTPS link
  through the native text hook.  A post-submit ambiguity only checks the reader
  type-3/MD5/serverId receipt and never sends a second picture or a link.
  Invalid/missing/foreign references get a local usage reply; nothing is uploaded.
  `生图结果：<任务编号>` remains the manual fallback and always returns the URL;
- groups, unapproved chats, assistant-mode chats and raw audio
  are outside this phase.  Image-shaped text in those chats is not intercepted.

The installed WeChatAgent program and its `dsh-social-bridge-plugin` package are
treated as **read-only**.  The installer only edits the target DSH profile's
`cordis.patch.yml` (with a backup).  Nothing here writes to
`D:/weChatAgent/app`, `D:/weChatAgent/data/workspace/packages`, or any secret.

## Why not a WeChatAgent API v2 ZIP plugin?

WeChatAgent's API v2 plugin contract gives a ZIP plugin `ctx.fetch(url, ...)`
with public HTTP(S) GET only: it rejects loopback targets and does not accept
custom headers.  The EnterpriseQABase integration endpoint requires a loopback
POST and a `Bearer` credential.  A ZIP plugin would therefore have to either
bypass its own permission model or fail.

This integration uses the supported **trusted DSH desktop plugin seam** instead:
a local DSH plugin row, loaded from a `file:///...` URL by the DSH profile.  It
runs as local host code, can call the loopback service with a Bearer token, and
participates in the native DSH `agent/pre-step` and `llm/stream` waterfalls.
The installed social bridge plugin is inspected read-only to learn the session
mapping and wire format; it is not modified.

## Data flow

```text
WeChat private message
  -> WeChatAgent bridge / DSH social bridge plugin
  -> EnterpriseQABase DSH plugin
       agent/pre-step:
         - resolve DSH session -> wechat:private:<id> from
           state/accounts/*/dsh-sessions.json (read-only)
         - require the chat in config/wechatagent.json (read-only)
         - require the chat in this plugin's allowedPrivateChats
         - extract the bridge <untrusted_chat> line and strip its speaker/voice
           annotation
         - only an approved private chat parses these explicit prefixes:
             查知识库：<question>          (also ASCII colon / spoken comma /
                                           ASR whitespace)
             保存个人信息：<supported explicit value>
             查看个人信息
             忘记个人信息：<supported field>
             生图：<description>           (colon or comma; ASCII/Chinese)
             图生图：任务 <task id>，<description>
             生图结果：<task id>
         - recognized lookup/prefix commands are local-only: no classifier and
           no cloud fallback; empty/invalid payloads get a local usage reply
         - supported name / reply_language / reply_format save/view/forget runs
           against the existing /api/integration/memory endpoints; unsupported
           fields, missing identity and missing `memory` permission get an
           honest local usage/fail-closed reply
         - an image prompt POSTs /api/integration/image/generate with only the
           prompt, a SHA-256-derived stable message key and an optional
           `reference_task_id`; the server fixes gpt-image-2 / 1:1 / 1K / n=1 /
           medium and returns a queued task id
         - image-to-image accepts only a completed generated task from the same
           credential, account and authorized private chat; the server validates
           its official result URL and sends it as `image_urls` to AICodeWith.
           Missing/cross-chat/cross-account/foreign/invalid references become a
           local usage reply; no URL or bytes are accepted from the client and
           nothing is uploaded
         - the queued acknowledgement is a local reply; a backend worker polls
           the task to completion and, for the same still-authorized private
           chat/account, tries one native `/SendImgMsg` picture first; only a
           definitive picture failure falls back to the official HTTPS link via
           the loopback native `/SendTextMsg` hook (at-most-once; no model turn)
         - `生图结果：<id>` remains available for manual status/link retrieval
         - group / unapproved / assistant / unmapped chats skip prefix parsing
           entirely and keep their original upstream path
         - ordinary text without a prefix (for example 总结我的项目经验) skips the
           KB API, memory API and classifier entirely and follows the normal
           upstream chat path (safe reconstruction if the chat is marked)
         - for a KB prefix, POST http://127.0.0.1:5000/api/integration/search
           with only the prefix payload
         - keep only body evidence from the configured kb_id
         - group rows by their file/page/section provenance
         - render full list/sentence boundaries; when the bounded reply must
           omit or cut content, append one explicit local "节选" notice
         - store the reply for this exact session + turn
       llm/stream:
         - return a synthetic completed assistant stream
         - the online model is never invoked for this turn
       session/event:
         - record the tagged user message and synthetic assistant seq
         - at turn/end, replace both surface events with a no-excerpt placeholder
       llm/stream (all later requests and purposes):
         - local query/pending reply: still answer locally even if an older turn
           is unscrubbed
         - marked/contaminated private chat + verified current user text:
           discard all prior user/assistant/tool messages, keep trusted system
           messages and the bridge-authored persona prefix, keep exactly one
           current utterance, remove tools, then call ctx.llm.stream() with a
           synthetic request marker and a sanitized socialInputWindow shell
         - if the host appended its exact SOCIAL_VOICE_NOTICE after the
           untrusted chat block, preserve that trusted RESPOND_VOICE capability;
           otherwise use the fixed text RESPOND hint
         - repair/seed/auxiliary/no-current-text: return a safe no-excerpt reply,
           never throw a turn error and never send the local answer to the model
  -> bridge parses `RESPOND: ...` and sends the text to WeChat
```

A recognized KB prefix never falls through to the online model: a local miss,
outage or empty payload returns a fixed local notice.  A recognized image prefix
is equally local-only: the prompt is sent only to the loopback Flask image API,
the result URL is rendered only after server-side HTTPS/allowlist validation, and
neither is sent to the online model.  Ordinary text without a
prefix is not a KB/preference/image request at all; the plugin returns the normal
decision and the ordinary online turn proceeds with only the original current
user text.  If the conversation is marked by an earlier local answer, the
existing safe reconstruction still applies.

Because the installed WeChatAgent social sender only delivers the final text of
the current turn, an asynchronous second DSH message is not a supported route.
The backend therefore owns a persisted T27 task worker: after the image task is
completed it revalidates the installed whitelist/work mode, the original
chat/account snapshot, the native hook health and the integration credential's
`image` permission, then sends **one** official-link text through the loopback
native `/SendTextMsg` endpoint.  `生图结果：<task id>` remains the manual fallback
and still returns the link even when automatic delivery is skipped or unconfirmed.

The real excerpt is delivered as the bridge's final text, but it is **not** left
on the DSH surface: the synchronous turn/end observer queues a surface
replacement that replaces the tagged user event and the synthetic assistant event
before the next request or compaction.  The replacement cites **every shadowed
surface node** in `sourceEventSeqs`, which is the live DSH session contract.

If that replacement is unsupported, the local private path still runs: a later
local query is answered locally, not rejected.  A later **ordinary** private
message is no longer permanently blocked: `llm/stream` reconstructs a fresh
provider request from trusted system/persona plus the verified current utterance,
so bridge-archived local excerpts and contaminated summaries never reach the
model.  Repair prompts, history seeds, auxiliary calls and turns without a
verified current utterance still receive a safe, no-excerpt synthetic reply
instead of a `turn_error`.  A durable, excerpt-free marker per conversation makes
this safe mode survive a fresh process or a rotated session; it does not delete
the bridge or DSH history on disk.

## Fail-closed rules

| Situation | Local API call | Result |
| --- | --- | --- |
| Group chat (`wechat:group:*`) | never | unchanged ordinary online chat; prefix-shaped text is not intercepted or stored |
| Private chat absent from WeChatAgent's private whitelist | never | unchanged ordinary online chat; prefix-shaped text is not intercepted or stored |
| Private chat absent from `allowedPrivateChats` | never | unchanged ordinary online chat; prefix-shaped text is not intercepted or stored |
| Session id missing/ambiguous in `dsh-sessions.json` | never | unchanged ordinary online chat; prefix-shaped text is not intercepted or stored |
| Work mode is `assistant` | never | unchanged ordinary online chat; prefix-shaped text is not intercepted or stored |
| Ordinary text without a prefix, including `总结我的项目经验` | never | normal upstream chat; no classifier, KB or memory call; marked chats use safe reconstruction |
| Supported `保存个人信息` / `查看个人信息` / `忘记个人信息` | memory API only | local save/view/forget; no online text or classifier |
| Unsupported/empty prefix payload, unsupported preference field, missing account/sender, missing `memory` permission | never | fixed local usage/fail-closed reply; no online text |
| Prefix command after a marked KB turn | local API only | local command reply before history guard, including a text image command attached to a current image; subsequent ordinary chat uses safe reconstruction |
| `查知识库` prefix, token/base/kb misconfigured | no request | fixed local "not configured" reply; online blocked |
| `查知识库` prefix, API failure/timeout | request attempted | fixed local "unavailable" reply; online blocked |
| `查知识库` prefix, no body evidence | request attempted | fixed local "no match" reply; online blocked |
| `生图` prefix, missing backend key / `image` permission / token | no paid call on missing key/permission | fixed local "not configured"/"not authorized" reply; online blocked |
| `生图` prefix, upstream create rejection | request attempted | local failed acknowledgement with a safe error code; no online fallback |
| `生图` prefix, upstream create timeout/network loss | request attempted | local `uncertain` acknowledgement; the stable key prevents an automatic second paid creation |
| `生图结果` before completion | status GET attempted | local "still generating"; no online fallback |
| `生图结果` with non-official HTTPS URL | status GET attempted | task marked failed locally; the URL is not rendered or sent to the model |
| Current image in an unmarked chat | never | existing image-aware `llm/stream` route; this plugin does not OCR or upload to the generation provider |
| Current image after a local marker | no KB/image-history request | safe reconstruction with the current image/caption only; older image/KB/chat history is excluded; existing image-aware route remains |
| File/audio marker after a local marker | no request | fixed safe notice; old history is not sent |
| Unscrubbed local tag / archived input window, but a verified ordinary current user message | no KB request | safe reconstructed model request: trusted system/persona + current utterance only; no excerpt |
| Current user message itself carries a local-reply phrase | no request | fixed safe local notice (no excerpt, no `turn_error`); online blocked |
| History seed or format-repair prompt with no verified current user message | no request | fixed safe notice; online blocked |
| Auxiliary call (compaction/summary) on a marked/contaminated chat | no request | fixed no-excerpt auxiliary text; local pending reply remains |
| Corrupt/unreadable local-chat marker | — | treated as marked; ordinary chat uses safe reconstruction, non-direct requests get a safe notice |

The two authorization gates are intentional: the installed WeChatAgent whitelist
is the outer authority, and the plugin's own allowlist is the explicit opt-in.
Both must name the exact private chat.

## Explicit prefix commands

Only explicit prefixes are local.  There is no classifier, automatic personal
lookup or keyword candidate gate.

| User text | Action |
| --- | --- |
| `查知识库：年假怎么规定？` | local KB search for `年假怎么规定？` |
| `查知识库: 年假怎么规定？` | same (ASCII colon) |
| `查知识库，年假怎么规定？` | same (spoken comma; `,` and `、` also accepted) |
| `查知识库 年假怎么规定？` | same (ASR whitespace) |
| `保存个人信息：我的名字叫张三` | local memory remember (`name`) |
| `保存个人信息：回复语言改成英语` | local memory remember (`reply_language`) |
| `保存个人信息：回复格式是列表` | local memory remember (`reply_format`) |
| `查看个人信息` | local memory list |
| `忘记个人信息：名字` | local memory forget (`name`, `reply_language` or `reply_format`) |
| `生图：一只橘猫坐在窗台上` | submit one fixed AICodeWith task; immediate local queued acknowledgement |
| `生图, 一只橘猫坐在窗台上` | same (ASCII/Chinese comma; whitespace-only is ordinary chat) |
| `图生图：任务 3，把背景换成雪地` | reuse completed task 3 only if same credential/account/private chat; pass its official result URL as `image_urls` |
| `生图结果：12` | fetch task 12 status; render the verified official HTTPS URL as local text |
| `总结我的项目经验` (no prefix) | ordinary upstream chat; no KB/memory/image/classifier call |
| `查知识库：` / `保存个人信息：地址…` / `忘记个人信息：生日` / `生图：` / `图生图：任务 3，` | fixed local usage; no online fallback |

A recognized prefix never falls through to the online model on a local miss,
empty payload, invalid value or API failure.  Group/unapproved/assistant chats
skip the parser and keep their original upstream path.

## Local evidence rendering

- Collection is bounded to 8 unique body rows, matching the maximum
  `searchLimit`; every row is capped at 800 characters.
- Rows sharing the same file/page/section provenance are grouped and rendered
  once under that source label, preserving which file/section supplied each
  block.
- The final reply remains bounded by `maxReplyChars` (default 1100).  It clips
  only at paragraph, list-line, sentence or clause boundaries; a forced cut gets
  an explicit ellipsis.
- A single `（本地检索结果较长，以上为相关节选；未展示的内容没有发送到线上模型。）`
  notice is appended only when a row/group was clipped, the 8-hit collection cap
  omitted results, or the reply budget omitted a whole group.  Short complete
  results carry no truncation claim.
- Table-of-contents/heading rows, ids, scores and internal chunk references
  never reach the reply.  The local reply still never goes to the online model.

## Private persistent preferences

Explicit preference prefixes in an authorized private chat are handled **before**
the online path and the contaminated-history guard:

- save/update: `保存个人信息：我的名字叫…`,
  `保存个人信息：回复语言改成英语`,
  `保存个人信息：回复格式是列表`
- view: `查看个人信息`
- forget one field: `忘记个人信息：名字`, `忘记个人信息：回复语言`,
  `忘记个人信息：回复格式`
- empty/unsupported payloads (`地址`, `生日`, `喜好`, …) get the fixed local usage
  reply; no value is stored or sent to the online model.

The plugin calls the existing `POST /api/integration/memory/{list,remember,forget}`
API and lets the server's `canonical_preference` validate all values.  It sends
only the trusted identity object plus the bounded key/value; it never sends the
command text, chat excerpt or free-form memory.  The identity is derived from:

- the DSH session mapping's private chat key (the DM peer is the sender);
- the account directory that owns that session mapping;
- `chat_type: dm`; `account_id` is the trusted account directory name.

Missing account/sender identity, a missing `memory` permission (403), a timeout or
a storage failure produces a fixed local no-storage reply.  Preference handling
is gated on **approved private** before parsing or intercepting: group,
unapproved, assistant-mode and unmapped conversations keep their original
upstream path.  Prefix-shaped text in those conversations is not stored, not
sent to memory/search/classifier, and is not tagged or marked.  A successful
private preference command is tagged, scrubbed at turn/end, and protected by the
durable marker, so later safe reconstruction sees only the current utterance and
cannot send the stored value or command text online.  A voice-transcribed command keeps the host-offered voice notice and can
receive a short `RESPOND_VOICE:` confirmation; ordinary voice/text chat after it
continues through safe reconstruction.

The existing MySQL table/service is reused for preferences; no new preference
table, migration, endpoint or credential is added.  The text-to-image path has
its own table, endpoint and `image` permission, described below.  Exact
persistent CRUD/isolation is covered by
`server/tests/test_t22_wechat_memory.py`; the DSH command gate/restart/voice paths
are covered by the plugin tests.

## Private image generation / image-to-image (AICodeWith async)

Only an approved private chat and only the explicit `生图：` / `生图,` or
`图生图：任务 <id>，` prefix reaches this path.  `生图 一只猫` and ordinary
sentences such as `帮我画一只猫` stay on the normal upstream chat rail.  Group,
unapproved, assistant-mode and unmapped conversations never parse the image
prefixes.  Image-to-image additionally requires an existing completed task with a
validated official result URL from the same credential, account and private chat;
the reference task id is not accepted from an unauthorized or foreign context and
no client-supplied `image_urls` are accepted.

The server-side contract is fixed; the request body cannot override it:

| Item | Fixed value |
| --- | --- |
| Create | `POST https://api.aicodewith.ai/v1/images/generations` |
| Poll | `GET https://api.aicodewith.ai/v1/tasks/{task_id}` |
| Model | `gpt-image-2` |
| Size / resolution | `1:1` / `1K` |
| Count / quality | `n=1` / `medium` |
| Auth | `Authorization: Bearer $AICODEWITH_API_KEY` |

- The AICodeWith key is read only by the Flask backend (`AICODEWITH_API_KEY` in
  the backend process environment).  It is never accepted from the request, the
  plugin config, the DSH profile, the credentials file or a response, and it is
  never logged.
- The integration credential needs the dedicated `image` permission.  That
  permission grants only task create/status; it does not grant `search`, `ask`,
  `memory`, document or KB access.  A missing key fails closed with HTTP 503
  `image_not_configured`.
- The plugin derives an opaque SHA-256 idempotency key from the approved private
  chat key, the stable inbound message id (the bridge `socialBatchId` when
  present), the prompt, and for image-to-image the reference task id.  The DSH
  session id is deliberately not included, so a rotated session does not create a
  second paid task.  Including the prompt/reference keeps different requests in
  one inbound batch distinct and prevents text-to-image/image-to-image key
  collisions.  The server stores only that key in `t_integration_image_task` with
  a `(client_name, idempotency_key)` unique constraint.  A retried turn or a
  restart hits the same row; it does not create a second paid upstream task.  A
  create timeout is recorded as `uncertain` and is deliberately **not** retried
  automatically, because the upstream task may already exist even though the
  response was lost.
- Image-to-image accepts only the internal `reference_task_id` (never a client
  URL).  The server looks up a `completed` row with non-empty `result_url` matching
  `client_name`, `chat_scope`, `recipient_key` and `account_id`; it re-validates the
  official HTTPS URL and passes `image_urls: [url]` on the AICodeWith create.  No
  bytes are uploaded and no new DB column is required.  Missing, cross-chat,
  cross-account, foreign-credential, non-completed or invalid-URL references get a
  local usage reply before any paid create.  The reference id is not stored; the
  plugin's idempotency key binds it.
- Each task is also bound to an opaque `chat_scope` = SHA-256 of the approved
  private chat key.  `生图结果` sends the current chat's scope; the status query
  filters by `(client_name, chat_scope, task_id)`, so another client or another
  private chat gets `not_found` even if it guesses a sequential task id.  The
  original `wechat:private:<id>` is stored only as `recipient_key` so the same
  completed task can be delivered back to the same chat; it is never returned by
  the status endpoint or sent to the model.  `account_id` is the installed
  `readerAccountId` (64-hex SHA-256 of the full reader account directory path),
  not the native hook's short database-folder name; the binding is described
  below.
- `POST /api/integration/image/generate` returns immediately with
  `{task_id, status:"queued"}`.  The plugin sends the queued acknowledgement as
  its final local text.  `GET /api/integration/image/tasks/<id>` still advances at
  most one bounded upstream poll per call, so a manual `生图结果` query works
  without the worker.  A single background worker also polls queued/processing
  rows on `IMAGE_TASK_POLL_SECONDS` and uses the same `AICODEWITH_MAX_POLLS` /
  deadline budget; completed/failed status is persisted, so a Flask restart can
  resume polling from the existing row.
- When a task is completed and `IMAGE_AUTO_DELIVERY_ENABLED` is on, the worker
  first tries exactly one native picture when `IMAGE_AUTO_IMAGE_ENABLED` is on:
  it downloads the validated official result within the T29 HTTPS/no-redirect/
  byte/pixel bounds, normalizes it to PNG under
  `state/hook/outgoing-images/eqa-*.png`, and submits
  `{"wxidorgid":"<wxid>","path":"<absolute PNG>"}` to `/SendImgMsg` with the
  native token and account header.  A definitive download/PNG/filesystem/HTTP/
  `ret != 0` failure marks the picture failed and falls through to the link
  text below.  A native timeout/5xx/malformed image submission is ambiguous:
  only a new outgoing type-3 row with the intended PNG's MD5/size and non-zero
  `serverId` can set `confirmed`; without it the picture is `unconfirmed`, and
  neither the picture nor the link is sent again.  A `sending` image row found
  after restart is receipt-checked only; a `preparing` image never reached
  `/SendImgMsg` and is safely retried.
- If picture delivery is disabled or has definitively failed, and the link
  fallback is allowed, the worker sends one text to the same original private
  chat: `生图完成：<official URL>` plus
  `（本机生图任务，未发送到线上模型）`.  The
  documented installed seam is the loopback native WeChatAgent hook:
  `GET /WeChatAgent/health` for version/account/native-text readiness and
  `POST /SendTextMsg` for the text.  The adapter's OneBot `send_private_msg` /
  `TextDeliveryStore` durable receipt path is internal to the bridge and is not
  exposed as a callable local HTTP API, so the native hook is the only viable
  seam.  `/SendTextMsg` itself returns only `ret` (submission accepted); after
  `ret=0` the worker ports the adapter's documented reader receipt check:
  poll `GET /api/v1/messages?talker=<wxid>&limit=100` for a new outgoing row
  with the exact text, new `localId`, and non-zero `serverId`.  Only that
  receipt sets `confirmed`; no receipt within the bounded receipt window sets
  `unconfirmed`.  The worker persists a `delivery_id` and is **at-most-once**:
  `pending` → `checking` → `sending` before the native POST; timeout/5xx/
  malformed native response also checks the same reader receipt once, then
  `confirmed` or `unconfirmed`; `ret != 0`/definitive 4xx becomes `rejected`; a
  `sending` row found after restart becomes `unconfirmed` without a second send.
  `confirmed` means the reader observed the matching outgoing text with a
  non-zero server message id; `unconfirmed` is honest ambiguity.  `accepted` is
  retained only for legacy rows.  Pre-submit infrastructure failures (missing
  config/token, reader or hook temporarily unavailable) keep the task `pending`
  for a later tick; they never send.  Authorization/account/whitelist/group/
  mapping failures become `skipped` so a revoked chat cannot be retried into a
  send.
- Before that send, the worker re-reads the installed `config/wechatagent.json`
  (private whitelist, `social` work mode, `runtime.sender=wechat-hook`), the
  current native hook health (`integration`, `backend`, `nativeTextSend`,
  `databaseAccounts == [reader account folder]`, optional expected version),
  the reader session mapping for the original synthetic chat id (exactly one
  private `username`, never `reader status.ownWxid`), and the integration credentials file
  (`image` permission and enabled bound user).  Group/unmapped/ambiguous/
  revoked/changed cases become `skipped` and the manual link remains available.
  `WECHATAGENT_ROOT` must point at the WeChatAgent `data/workspace`; without it,
  the task stays `pending` and no automatic send is attempted (the manual
  `生图结果` link remains available).  The foreground
  `wechat-input` sender is not supported by this seam and is skipped.  If the
  optional `WECHATAGENT_DSH_PATCH` points at the DSH profile's
  `cordis.patch.yml`, the worker also re-reads the managed plugin block and
  requires the original chat in `allowedPrivateChats`; a missing/corrupt block
  fails closed (`plugin_allowlist_unverified`) and a removed chat is
  `plugin_allowlist_revoked`.  Without that optional path, the plugin-level
  opt-in is enforced at task creation; the installed WeChatAgent whitelist/work
  mode/account and the integration `image` permission are still rechecked before
  send.
- Result URLs must be HTTPS, credential-free, on the exact official result host,
  and any explicit port must be 443.  The official
  `api.aicodewith.com` host is rewritten to `api.aicodewith.ai` preserving path
  and query.  Unknown hosts, HTTP, userinfo, non-443 ports, empty paths and
  oversized URLs fail closed.  The manual-link path does **not** download the
  result URL, so no integration/native credential is sent to the result host.
  The T29 picture path may download it only through this exact-host/no-redirect
  validator, with no credentials, a bounded deadline/byte/pixel budget and a
  local PNG normalization; no token or prompt is attached to that GET.
- All upstream requests use a no-redirect opener; a 3xx is refused rather than
  followed with `Authorization`.  Every request has a socket timeout and an
  overall task deadline (`AICODEWITH_TASK_TIMEOUT_SECONDS`), and polling is
  bounded by both `AICODEWITH_MAX_POLLS` and
  `AICODEWITH_POLL_INTERVAL_SECONDS`.
- Prompts are not stored in MySQL and are not logged.  The result URL is stored
  only in the task row and in the local WeChat text; it is not sent to the model.
  The local image reply carries `（本机生图任务，未发送到线上模型）`, is tagged
  `wechatKbLocal` with mode `image`/`image-status`, is scrubbed at turn/end, and
  sets the durable per-chat marker.  The plugin also marks the chat **before** the
  create HTTP request, so a later background auto-delivery can never be the first
  local marker.  Later ordinary private messages therefore use the existing safe
  reconstruction and see only the current utterance.  As with the other local
  prefixes, marking the chat intentionally drops earlier online chat context from
  later ordinary turns; this is the existing history-protection trade-off, not a
  new relaxation.

### Verified account identity binding

Installed read-only facts:

- `scripts/reader-account-state.mjs` computes
  `readerAccountDirectory(root, {dbPath, myWxid})` (db_storage parent, myWxid
  subdirectory, `realpath`, Windows lowercase) and
  `readerAccountId = sha256(readerAccountDirectory)`;
  `active-account.json` stores that 64-hex id.
- The DSH bridge stores sessions under `state/accounts/<readerAccountId>`, which
  is the plugin's `resolved.account`.
- `scripts/reader-api.py` returns
  `accountDirectory: reader.account.name` — only the **basename** — plus
  `ownWxid` from `/api/v1/reader/status`.
- `scripts/wechat-account-check.mjs`/`hook-onebot.mjs` compare
  `health.databaseAccounts[0].toLowerCase()` to that reader **basename**.

Exact formula:

```text
directory    = readerAccountDirectory(root, WeFlow-config.json{dbPath, myWxid})
account_id   = sha256(directory)          # state/accounts/<account_id>
hook_account = basename(directory)        # native databaseAccounts[0]
```

Pre-send equalities (all required; any failure is `account_changed`/skip):

```text
active-account.json.id == task.account_id == sha256(directory)
reader status.accountDirectory == basename(directory)
hook health.databaseAccounts == [basename(directory)]
```

`reader status.ownWxid` must be present and is used to exclude the bot's own
session from the recipient mapping.  `state/wechat-io-config.json`'s `self_wxid`
may be empty/legacy and is **not** used as the account binding.  `WeFlow-config`'s
`myWxid` is only an input to `readerAccountDirectory` (folder selection), not a
required equality with `ownWxid`.

The 64-hex `account_id` must never be compared directly to
`databaseAccounts`.  An actual account switch changes
`active-account.json.id` and the recomputed hash, so it still fails closed.

### Recovering a skipped task (for example id 1) without a new paid image

An `account_changed` skip happens before the native `sending` transition, so no
message was submitted for that task.  After deploying the fixed backend:

1. Read-only task check:

```sql
SELECT id, status, delivery_state, delivery_error, image_state, image_error,
       account_id, recipient_key, result_url <> '' AS has_result_url
FROM t_integration_image_task
WHERE id = 1;
```

2. Read-only live account check (prints no token; run from the WeChatAgent
   `data\workspace`):

```powershell
node --input-type=module -e "import fs from 'node:fs'; import path from 'node:path'; import crypto from 'node:crypto'; import {activeReaderAccount,readerAccountDirectory} from './scripts/reader-account-state.mjs'; const root=process.cwd(); const s=JSON.parse(fs.readFileSync('state/weflow/WeFlow-config.json','utf8')); const d=readerAccountDirectory(root,s); console.log(JSON.stringify({active:activeReaderAccount(root).id,computed:crypto.createHash('sha256').update(d).digest('hex'),hookAccount:path.basename(d)}));"
```

3. Only if `account_id` equals the printed `active`/`computed` id, and
   `recipient_key` is still the original private chat, reset the delivery and
   image state.  The worker will then re-download the existing `result_url` and
   try the native picture first; this does not create an AICodeWith task and does
   not charge:

```sql
UPDATE t_integration_image_task
SET delivery_state = 'pending',
    delivery_error = '',
    delivery_id = '',
    delivery_attempted_at = NULL,
    delivery_finished_at = NULL,
    image_state = 'pending',
    image_error = '',
    image_path = '',
    image_md5 = '',
    image_size = 0,
    image_attempted_at = NULL,
    image_finished_at = NULL
WHERE id = 1
  AND status = 'completed'
  AND delivery_state = 'skipped'
  AND delivery_error = 'account_changed'
  AND recipient_key LIKE 'wechat:private:%'
  AND account_id = '<printed-active-or-computed-64-hex>';
```

4. The running worker will revalidate, try one native picture, and only on a
   definitive picture failure fall back to one link.  If the current whitelist,
   work mode, reader/hook, `image` permission or optional plugin allowlist no
   longer matches, it skips again; `生图结果` remains the manual link.

Do **not** reset a link `sending`/`unconfirmed` task, an image `sending` or
`unconfirmed` task, or any `sending` image (it may already have been submitted).
Do not reset a task whose `account_id` belongs to a different
account; that would cross the account boundary.  If the account genuinely
changed, keep the task skipped and use the manual URL; a new `生图` would create
a new paid image.

**Native picture delivery (T29).**  The installed WeChatAgent 4.1.15.13+ native
hook documents `POST /SendImgMsg` with `{"wxidorgid":"<wxid>","path":"<absolute
local image path>"}`.  The path must be under `state/hook/outgoing-images`, and
the hook accepts PNG/JPEG/WebP up to 32 MiB.  The same Bearer native token and
`X-WeChatAgent-Account: <reader account basename>` headers are required.  `ret=0`
is submission only; the reader must show a new outgoing `localType=3` row with a
non-zero `serverId` and the intended image's MD5/size.  This phase downloads the
official result only through the existing exact HTTPS host/no-redirect/no-credential
validator, bounds the temporary download, normalizes it to PNG, writes it under
`state/hook/outgoing-images/eqa-*.png`, and submits once.  A definitive download,
PNG, filesystem, HTTP 4xx or `ret != 0` failure marks the image failed and falls
back to the existing official-link text delivery.  A timeout/5xx/malformed native
response is ambiguous: only the type-3/MD5 receipt is checked; no link is sent and
no image is resubmitted.  A `sending` row found after restart is receipt-checked
only; a `preparing` row never reached `/SendImgMsg` and may be safely retried.
`生图结果：<id>` still returns the manual URL.

## Files

| File | Purpose |
| --- | --- |
| `index.mjs` | DSH plugin export |
| `plugin.mjs` | hook wiring, turn/end surface scrub, outbound guards, synthetic stream |
| `policy.mjs` | intent classification, evidence guard, authorization, bounded rendering, local-reply tripwire |
| `state.mjs` | read-only WeChatAgent whitelist/session mapping cache |
| `local-history.mjs` | durable excerpt-free per-chat local-history marker |
| `kb-client.mjs` | loopback-only search, KB-intent, memory and image task API client |
| `preferences.mjs` | explicit name/language/reply-format command parser and local renderers |
| `install.mjs` | `inspect` / `install` / `verify` / `uninstall` profile tool |
| `cordis.patch.yml` | optional DSH bundle layer (disabled by default) |
| `tests/` | 137 mocked Node tests; no server, WeChat, DSH session or real token |

## Configuration

The installer writes this row into the DSH profile patch:

```yaml
- insert:
    - id: wechat-kb-local-bridge
      name: "file:///.../server/integrations/wechat_dsh/index.mjs"
      config:
        {
          "projectRoot": "D:\\weChatAgent\\data\\workspace",
          "baseUrl": "http://127.0.0.1:5000",
          "kbId": 1,
          "allowedPrivateChats": ["wechat:private:123456789"],
          "tokenEnv": "KB_INTEGRATION_TOKEN",
          "tokenFile": "",
          "markerFile": "E:\\work\\project\\study-python\\EnterpriseQABase\\runtime\\wechat-kb\\local-chats.json",
          "requestTimeoutMs": 6000,
          "imageTimeoutMs": 20000,
          "imageStatusTimeoutMs": 20000,
          "searchLimit": 6,
          "maxReplyChars": 1100,
          "autoLookup": true,
          "kbIntentRouting": true,
          "kbIntentTimeoutMs": 2500,
          "scrubLocalHistory": true
        }
```

| Key | Meaning |
| --- | --- |
| `projectRoot` | WeChatAgent `data/workspace`; must be absolute |
| `baseUrl` | loopback only (`127.0.0.1`, `localhost`, `::1`); no path/credentials |
| `kbId` | positive target knowledge base id; the server still enforces its own scope |
| `allowedPrivateChats` | explicit opt-in list of `wechat:private:<id>` (bare numeric ids are normalized) |
| `tokenEnv` | environment variable holding the plaintext integration token |
| `tokenFile` | optional absolute path to a project-owned token file; takes precedence over `tokenEnv` |
| `markerFile` | excerpt-free per-chat local-history marker; absolute path, default under `runtime/wechat-kb/` |
| `requestTimeoutMs` | 1000–15000 ms; one search per selected turn |
| `imageTimeoutMs` | 1000–20000 ms; one image-task create request |
| `imageStatusTimeoutMs` | 1000–20000 ms; one image-task status request |
| `searchLimit` | 1–8 results requested |
| `maxReplyChars` | 300–4000; one bounded WeChat reply |
| `autoLookup` | legacy compatibility field; the prefix-only DSH path does not use an automatic probe |
| `kbIntentRouting` | legacy compatibility field; the prefix-only DSH path does not call `/kb-intent` |
| `kbIntentTimeoutMs` | legacy compatibility field; retained for existing config rows |
| `scrubLocalHistory` | DSH-surface scrub of earlier local turns; if unsupported, local replies still run, ordinary private chat uses safe reconstruction, and non-direct/auxiliary requests get safe notices (default true) |

The token is never written by the installer and never logged.  The installer
prints only the variable name or the token-file path.  Prefer a user-level
environment variable for the DSH process, or a project-owned token file outside
the repository and outside the installed app.  Do not put the token in
`cordis.patch.yml`.

The EnterpriseQABase integration credential needs `search` for `查知识库`,
the dedicated `memory` permission for `保存个人信息`/`查看个人信息`/
`忘记个人信息`, and the dedicated `image` permission for
`生图`/`图生图`/`生图结果`.
The prefix-only DSH plugin does **not** require `kb:intent` and
does not call `/kb-intent`.  Phase 1 does **not** need `ask`; `/api/integration/ask`
remains denied to a `search + memory + image` credential.  The deployed `search`-only
credential keeps working for `查知识库`, but preference prefixes get a 403/local
reply until an operator grants `memory`, and image prefixes get a 403/local reply
until an operator grants `image`.  No credential is edited by this
repository.

### Server-side automatic delivery environment

These are Flask process variables, not fields in the DSH plugin row.  Without
`WECHATAGENT_ROOT` the worker still polls task status but leaves automatic
delivery pending (no send); `生图结果` remains the manual path.

| Variable | Meaning |
| --- | --- |
| `WECHATAGENT_ROOT` | Absolute WeChatAgent `data/workspace`; required for automatic delivery |
| `WECHATAGENT_DSH_PATCH` | Optional absolute DSH `cordis.patch.yml`; if set, rechecks the managed plugin block's `allowedPrivateChats` |
| `IMAGE_AUTO_DELIVERY_ENABLED` | Total auto-delivery switch, default on |
| `IMAGE_AUTO_IMAGE_ENABLED` | Prefer native picture; default on. If off, the existing link path is used |
| `IMAGE_TASK_WORKER_ENABLED` | Start the single background worker in `run_server`, default on |
| `IMAGE_TASK_POLL_SECONDS` / `IMAGE_TASK_BATCH` | Worker poll cadence and batch size; reuse the T27 poll/ deadline budget |
| `IMAGE_DELIVERY_TIMEOUT_SECONDS` | Per native/reader HTTP request timeout |
| `IMAGE_DELIVERY_RECEIPT_TIMEOUT_SECONDS` / `IMAGE_DELIVERY_RECEIPT_POLL_SECONDS` | Bounded text/type-3 receipt window and poll interval |
| `IMAGE_DOWNLOAD_TIMEOUT_SECONDS` / `IMAGE_DOWNLOAD_MAX_BYTES` | Bounded official image download deadline/bytes |
| `IMAGE_PNG_MAX_BYTES` / `IMAGE_MAX_PIXELS` | Normalized PNG size and decoded-pixel caps |
| `IMAGE_OUTGOING_KEEP` / `IMAGE_OUTGOING_MAX_AGE_SECONDS` | Cleanup policy for this service's `eqa-*.png` only |
| `IMAGE_DELIVERY_MAX_RESPONSE_BYTES` / `IMAGE_DELIVERY_MAX_TEXT_CHARS` | Native JSON response and outgoing-text bounds |

## Legacy server-only `/kb-intent` endpoint

**The DSH plugin no longer calls this endpoint.**  It remains in the server for
other integration clients and for the existing server tests; private routing in
this plugin is deterministic prefix parsing.  The following notes describe that
legacy endpoint only, not the WeChat private chat path.

An explicit local-KB prefix and explicit preference prefixes bypass the model.
The old endpoint classified an ambiguous approved-private utterance as
`chat`, `kb` or `preference`:

```text
POST /api/integration/kb-intent
Authorization: Bearer <integration token with kb:intent>
{"text": "<extracted current utterance>"}
```

The endpoint accepts exactly `text`; it rejects documents, attachments,
`kb_id`/`doc_id`, history, window data and `has_recent_upload`.  It does not read
MySQL, Chroma or any knowledge-base snippet.  A credential with `kb:intent`
alone is enough for this route; `search`/document/SQL/`ask` scopes are not
touched.  A `search + kb:intent` credential can classify but receives
`scope_denied` from `/api/integration/ask`.  Success carries only
`{"status":"ok","source":"local|online","intent":{"kind":"chat|kb|preference"}}`;
there is no preference value in the response.

`preference` is advisory only.  A client that calls this legacy endpoint must
never write/delete from the result.  The DSH plugin does not call it at all;
explicit preference prefixes are parsed and handled locally.

The local model comes from `KB_INTENT_LOCAL_MODEL` when set, otherwise
`LLM_MODEL`.  It must already appear in `/api/ps`; the endpoint deliberately
does **not** cold-load a model on the request path.

Provider order:

1. **Already-loaded local Ollama model.** The endpoint probes `/api/ps`, takes
   a short resource lease, and uses `num_predict=16` with a 1.2 s call timeout.
   A cold model is not loaded just to classify.
2. **Optional DeepSeek Flash.** Disabled by default.  It is used only when the
   local model is unavailable and the text is ordinary ambiguous text with no
   personal/private marks, document-routing wording, URL, email or phone.  It
   receives only the classification text, never documents, excerpts, history or
   attachments.  The server must be configured with `provider=openai`, model
   `deepseek-flash`, and an allowlisted DeepSeek host.

Server environment knobs:

| Variable | Default | Meaning |
| --- | --- | --- |
| `KB_INTENT_LOCAL_MODEL` | `LLM_MODEL` | dedicated already-loaded local classifier model (for example `qwen3:0.6b`) |
| `KB_INTENT_LOCAL_TIMEOUT_SECONDS` | `1.2` | local model call timeout |
| `KB_INTENT_LOCAL_PROBE_SECONDS` | `0.35` | `/api/ps` loaded-model probe |
| `KB_INTENT_LOCAL_LEASE_WAIT_SECONDS` | `0.2` | maximum local lease wait |
| `KB_INTENT_ONLINE_ENABLED` | `0` | opt in to DeepSeek Flash classification |
| `KB_INTENT_ONLINE_MODEL` | `deepseek-flash` | required online model |
| `KB_INTENT_ONLINE_HOSTS` | `api.deepseek.com` | comma-separated HTTPS hosts |
| `KB_INTENT_ONLINE_TIMEOUT_SECONDS` | `2.0` | strict online timeout |

A caller that uses this legacy endpoint must treat `timeout`, `invalid`,
`unavailable`, 403/404 or a transport failure as a local decision.  The DSH
plugin does not use this endpoint; its prefix commands never fall through to the
online model.  Recent-attachment/document routing is **not** a supported route.

Server tests:

```powershell
cd server
.\.venv\Scripts\python.exe -m unittest tests.test_t26_kb_intent -v
```

## Install (read the whole section first)

1. Confirm EnterpriseQABase is running on loopback and the integration is
   enabled:

   ```powershell
   Invoke-RestMethod http://127.0.0.1:5000/api/health
   # expect: status = ok
   ```

2. Put the integration token where the DSH process can read it.  Either set a
   user environment variable named `KB_INTEGRATION_TOKEN`, or create a
   project-owned file and pass its path with `--token-file`:

   ```powershell
   # operator-created secret; do not commit and do not put it under D:/weChatAgent
   $tokenFile = 'E:\work\project\study-python\EnterpriseQABase\runtime\wechat-kb\token'
   New-Item -ItemType Directory -Force (Split-Path $tokenFile) | Out-Null
   Set-Content -NoNewline -Path $tokenFile -Value '<integration token>'
   ```

3. Stop WeChatAgent and DSH from the tray.  Inspect the live state read-only:

   ```powershell
   node server/integrations/wechat_dsh/install.mjs inspect `
     --profile "$env:USERPROFILE\.dsh\profiles\desktop" `
     --project-root "D:\weChatAgent\data\workspace" `
     --check-health --json
   ```

4. Dry-run the install (no write), then apply it:

   ```powershell
   node server/integrations/wechat_dsh/install.mjs install `
     --profile "$env:USERPROFILE\.dsh\profiles\desktop" `
     --project-root "D:\weChatAgent\data\workspace" `
     --kb-id 1 `
     --chat "wechat:private:123456789" `
     --token-file "E:\work\project\study-python\EnterpriseQABase\runtime\wechat-kb\token"

   # after reviewing the dry-run output
   node server/integrations/wechat_dsh/install.mjs install `
     --profile "$env:USERPROFILE\.dsh\profiles\desktop" `
     --project-root "D:\weChatAgent\data\workspace" `
     --kb-id 1 `
     --chat "wechat:private:123456789" `
     --token-file "E:\work\project\study-python\EnterpriseQABase\runtime\wechat-kb\token" `
     --apply
   ```

   The installer:
   - refuses a profile under `D:/weChatAgent/app` or
     `D:/weChatAgent/data/workspace/packages`;
   - backs up `cordis.patch.yml` before writing;
   - is idempotent (one managed block, same content on re-run).

Use **either** this patch installer or the optional DSH bundle
(`dsh plugin --profile desktop add <this-directory>`), not both: both contribute
the same `wechat-kb-local-bridge` row id.  The patch installer is the supported
path in this phase because it needs no pnpm/network step and keeps the config in
the profile's own patch layer.

5. Verify the composed DSH tree and the saved row:

   ```powershell
   node server/integrations/wechat_dsh/install.mjs verify `
     --profile "$env:USERPROFILE\.dsh\profiles\desktop" --json

   dsh --profile desktop --dump-config | Select-String 'wechat-kb-local-bridge'
   ```

6. Start DSH and WeChatAgent again.  Send a private text message such as
   `帮我查一下知识库里的年假规定` or `我的项目经历`.  A local reply starts with
   `RESPOND:` internally; the bridge sends the visible text.  The plugin logs only
   metadata (`mode`, `status`, `chars`, `evidence`) through the DSH logger and
   never the query, excerpts, file names, ids or token.

Uninstall (dry-run without `--apply`):

```powershell
node server/integrations/wechat_dsh/install.mjs uninstall `
  --profile "$env:USERPROFILE\.dsh\profiles\desktop" --apply
```

Restart DSH after install/uninstall; the profile patch is read at startup.

## Verification

All automated checks are offline and mocked:

```powershell
node --test "server/integrations/wechat_dsh/tests/*.test.mjs"
```

Observed on 2026-12-02:

```text
tests 97
pass 97
fail 0
```

Additional contract checks (read-only, against the installed DSH/WeChatAgent
packages; run from the repository root):

```powershell
# 1. DSH composes the profile patch without "entry not found"
$tmp = Join-Path $env:TEMP 'dsh-wechat-kb-selftest'
$env:DSH_HOME = $tmp
dsh --profile smoke --from-default-profile headless --dump-config | Out-Null

node --input-type=module -e "import fs from 'node:fs'; import {formatBlock} from './server/integrations/wechat_dsh/install.mjs'; fs.writeFileSync(process.argv[1], formatBlock({enabled:true,projectRoot:'D:/weChatAgent/data/workspace',baseUrl:'http://127.0.0.1:5000',kbId:1,allowedPrivateChats:['wechat:private:123456789'],tokenEnv:'KB_INTEGRATION_TOKEN',tokenFile:'',autoLookup:true,kbIntentRouting:true,kbIntentTimeoutMs:2500,markerFile:'E:/work/project/study-python/EnterpriseQABase/runtime/wechat-kb/local-chats.json',requestTimeoutMs:6000,searchLimit:6,maxReplyChars:1100,scrubLocalHistory:true}));" (Join-Path $tmp 'wechat-kb.patch.yml')

dsh --profile smoke --patch (Join-Path $tmp 'wechat-kb.patch.yml') --dump-config |
  Select-String 'wechat-kb-local-bridge'
# observed: the composed row appears and there is no "entry ... not found"

# 2. the synthetic stream satisfies DSH's BlockAssembler
node --input-type=module -e "import {BlockAssembler} from 'file:///D:/Develop/nodejs/node_global/node_modules/@deepseek-ai/dsh/node_modules/@deepseek-ai/dsh-llm/lib/index.js'; const a=new BlockAssembler(); for (const c of [{type:'block-start',index:0,blockType:'text'},{type:'text-delta',index:0,text:'RESPOND: 测试'},{type:'block-end',index:0,block:{type:'text',text:'RESPOND: 测试'}},{type:'finish',reason:{kind:'stop'}}]) a.push(c); console.log(JSON.stringify({blocks:a.blocks(),finish:a.finish}));"
# observed: {"blocks":[{"type":"text","text":"RESPOND: 测试"}],"finish":{"kind":"stop"}}

# 3. the WeChatAgent bridge accepts the local reply without a format repair
node --input-type=module -e "import {parseSocialDecision} from 'file:///D:/weChatAgent/data/workspace/components/qq-bridge/src/core/decision-format.js'; console.log(JSON.stringify(parseSocialDecision('RESPOND: 本地原文', {}, {maxChars:1200,allowTextParts:true,maxTextParts:2})));"
# observed: decision=RESPOND, no INVALID / repair
```

Read-only live inspection (no install):

```powershell
node server/integrations/wechat_dsh/install.mjs inspect `
  --profile "$env:USERPROFILE\.dsh\profiles\desktop" `
  --project-root "D:\weChatAgent\data\workspace" `
  --check-health --json
```

Observed at the final read-only check:

- `installed: true` — the live profile was installed during live testing
  outside this change; **this turn did not install, edit, restart or delete it**.
- `configValid: true`; `configOk: true`; private whitelist `123456789`; work mode
  `social`; the private session is `approved: true` and the group is
  `not_private`.
- `health.ok: true` (EnterpriseQABase `/api/health` returned 200).
- The running DSH process may still have the pre-fix module loaded; restart is
  required to load this change.  I did not restart it.

### Live metadata-only diagnosis

The live social session was decompressed read-only and inspected as metadata
only (no chat text was printed or stored):

- the next-turn `user/message` events had source keys
  `socialBatchId`, `socialArchiveRowIds` and `socialWindowReplyDedup`;
- their text shape was a bridge wrapper with a `<untrusted_chat>` block, a
  speaker/voice-transcript prefix, window/runtime-context material and the
  final-output hint — not the bare user query;
- separate `socialInputWindow` + `socialBootstrap` messages carried earlier
  local-answer text; runtime context used `source.kind == "runtime-context"`;
- the old plugin classified the whole wrapper, missed the anchored
  `我的项目经历` intent, and returned the safe history notice.

After the extraction fix, a metadata-only re-check of the persisted events at
seq 261/275/283 reports `eligible=true`, `mode=personal` for all three, while
still not printing their text.  The later safe-reconstruction fix replaces the
permanent notice for an ordinary current utterance; repair/seed/auxiliary turns
still get the fixed notice.  The running process still needs a restart to load
that code.

### Historical `/kb-intent` unavailable — read-only diagnosis

This diagnosis applied to the superseded model-first private path.  The current
prefix-only plugin does **not** call `/kb-intent`, so an unloaded local model no
longer blocks ordinary chat or prefix commands.

Read-only local model state showed:

- `GET http://127.0.0.1:11434/api/ps` returned `{"models":[]}` — **no model was
  loaded**;
- `/api/tags` showed installed but cold models including `qwen3:0.6b` and
  `qwen3:8b`;
- `Config.OLLAMA_BASE_URL` is loopback and the default `Config.LLM_MODEL` is
  `qwen3:8b`; the running classifier therefore found no already-loaded model;
- the external classifier is disabled by default, so `/kb-intent` returned
  `unavailable`.

The root cause is **no loaded local classifier model**, not the semantic prompt
or the DSH bridge.  No model was loaded, no live config was edited and no secret
was read during this diagnosis.

Exact prerequisites for the **legacy server endpoint only** (not needed by the
prefix-only DSH plugin):

1. Deploy/restart EnterpriseQABase with this code.
2. Set the server process environment to a dedicated lightweight model, for
   example `KB_INTENT_LOCAL_MODEL=qwen3:0.6b`.  If unset, `LLM_MODEL` is used.
3. Preload and keep that exact model resident in Ollama, for example
   `ollama run qwen3:0.6b` (or an `/api/generate` warm-up with a suitable
   `keep_alive`).  Confirm `GET /api/ps` lists it.
4. Keep `KB_INTENT_ONLINE_ENABLED=0` for local-only classification.
5. Ensure the calling integration token has `kb:intent`.

## Remaining work (not in this phase)

- **Live verification**: the live profile is installed, but this change was not
  loaded by a restart and no real WeChat message was sent by this turn.  The
  installer itself was exercised against temporary profiles only; the live
  profile and marker were inspected read-only.
- **Text-to-image live verification**: the AICodeWith path was exercised only
  against mocked HTTP, an in-memory SQLite database and synthetic DSH messages.
  No real key was read, no paid API call was made, no result URL was downloaded,
  and no WeChat/DSH message was sent.  A live check must be performed by the
  operator after deploying the backend and granting the `image` permission.
- **Automatic link delivery live verification**: the native
  `/WeChatAgent/health` + `/SendTextMsg` path was exercised only through a fake
  loopback workspace/token and mocked HTTP.  No real `config/wechatagent.json`,
  `native-token.txt`, `wechat-io-config.json`, reader token or Hook was read in
  this turn; no actual message was sent.  A live check should use a
  non-sensitive private test chat and be performed by the operator.
- **Receipt semantics**: `/SendTextMsg` itself returns only `ret`, not a WeChat
  server receipt.  After `ret=0` the worker ports the adapter's documented reader
  receipt check: a new outgoing row with the exact text, new `localId`, and
  non-zero `serverId` -> `confirmed`; otherwise `unconfirmed`.  A native
  timeout/5xx/malformed response also gets one bounded reader-receipt check, then
  `confirmed` or `unconfirmed`; it is never resent.  `accepted` is retained only
  for legacy rows.  The adapter's internal `TextDeliveryStore` is still not a
  callable HTTP API, but the documented reader messages endpoint supplies the
  same text/serverId evidence without a second submission.
- **Delivery seam prerequisites**: automatic delivery requires
  `WECHATAGENT_ROOT`, `runtime.sender=wechat-hook`, a native Hook reporting
  `integration=WeChatAgent-1`, `backend=wechat-hook`, `nativeTextSend=true`, one
  matching `databaseAccounts` entry, and a unique reader session mapping to the
  original synthetic chat id.  The foreground `wechat-input` sender is not
  supported.  If `WECHATAGENT_DSH_PATCH` is not set, the plugin-level
  `allowedPrivateChats` opt-in is enforced at creation only; setting it rechecks
  the managed block before send.  The installed whitelist/work mode/account and
  the integration `image` permission are always rechecked.
- **Native picture delivery**: the installed 4.1.15.13+ hook exposes
  `/SendImgMsg` for an absolute local path under `state/hook/outgoing-images`
  (PNG/JPEG/WebP, <=32 MiB) with the native token and account header.  This phase
  uses it for the approved private image task, with a bounded official download
  normalized to PNG, a type-3/MD5/serverId receipt, definitive-failure link
  fallback, and no resend/fallback for ambiguity.  It does not write the bridge's
  private `pendingReplies`/delivery state or modify installed files.
- **Strict result host**: the backend accepts only the exact official result host
  `api.aicodewith.ai`, rewriting the matching `api.aicodewith.com` host to `.ai`.
  If the provider later returns a different official subdomain for generated
  files, that host must be added to the server's exact allowlist and covered by
  tests; wildcards and arbitrary redirects are intentionally not accepted.
- **Result URL download**: the manual link path validates but does not fetch the
  URL; only the approved T29 picture path downloads it, through the exact official
  HTTPS host, no redirects, no credentials, a bounded byte/deadline budget, and a
  pixel cap.  The bytes are normalized to a local PNG under
  `state/hook/outgoing-images` and are not stored in MySQL; the DB stores only the
  path, MD5 and size.  The manual URL may expire; the user is told to open it
  promptly.
- **Current images / attachments**: for an authorized private chat, the safe-history
  reconstruction preserves **only the current** user image/image_url blocks plus
  the current caption and trusted system/window prefix; it never includes an older
  image, KB excerpt or chat history.  The current image then enters the existing
  image-aware `llm/stream` route, so any existing local OCR/vision handling remains
  in effect.  This plugin does not add an OCR call, an image upload to the
  generation provider, or a new attachment store.  Files, audio and document
  follow-up still skip the local path and keep normal WeChatAgent behavior;
  text image commands are handled before the history guard, including when the
  command is attached to a current image.  A bridge format-repair wrapper carrying
  the current image is handled with a fixed safe repair prompt; its repair text is
  not sent.  Image-model output missing `RESPOND` or empty OCR is normalized to a
  meaningful local no-text reply rather than a safe-history notice.
- **Voice**: raw audio blocks and `[User sent audio: ...]` turns are still
  skipped/ineligible.  A bridge-provided ASR transcript is accepted as text with
  its `[语音转写...]` annotation stripped.  For outbound voice, the safe
  reconstruction preserves the host's exact `SOCIAL_VOICE_NOTICE`/`RESPOND_VOICE`
  instruction only when that trusted notice was appended to the current turn;
  otherwise it uses the fixed text `RESPOND` hint.  A user copy of the notice
  inside `<untrusted_chat>` cannot enable voice.
- **Memory**: only the existing T22 WeChat preference table/service is reused for
  explicit name/reply-language/reply-format commands in authorized private chats.
  No free-form memory, member memory, chat excerpt or attachment is stored.  The
  social bridge's member memory remains untouched.
- **Local generation**: phase 1 returns bounded extractive source text, not a
  local LLM answer.  Adding Ollama generation would require the `ask` permission
  and a separate local-only verification.
- **Direct pre-model reply**: no supported WeChatAgent direct text route exists
  for an ordinary social private chat.  API v2 `ctx.reply` is a post-model tool
  application; `/plugin-actions` returns to its caller; `diary-question` is
  diary-only; notifications are assistant-only; voice routes are voice-only.
  The plugin therefore uses the synthetic final-text path plus fail-closed
  outbound guards.  Implementing a truly pre-model direct reply would require a
  change in the installed bridge and a separate review.
- **DSH surface vs durable log**: the turn/end observer replaces the tagged user
  event and synthetic assistant event on the DSH surface before the next request
  or compaction.  `sourceEventSeqs` includes every shadowed surface node, which
  is the live `dsh-session` contract.  The shadowed raw events remain in the
  durable session log (as DSH requires for surface replacement); current DSH
  `deriveMessages()` and compaction operate on the surface, not the shadowed
  range.  A future DSH feature that reads raw shadowed events would need a new
  guard.
- **Safe reconstruction replaces the permanent notice**: when history cannot be
  scrubbed, an ordinary private chat request is rebuilt from trusted system
  messages/persona and the verified current utterance.  It does not include DSH
  tool history, prior assistant/user messages, bridge archive rows or
  `socialBootstrap` summaries.  The synthetic `socialInputWindow` shell exists
  only to satisfy the installed native-context request guard; it carries no chat
  history.  The inner `ctx.llm.stream()` call is tagged with a private symbol so
  this plugin passes it through once instead of re-sanitizing recursively.  A
  repair/seed/aux call or a turn without a verified current text still receives a
  fixed no-excerpt notice.
- **Compaction is suppressed for a marked chat**: any auxiliary purpose for a
  chat that has used the local path gets the safe no-excerpt notice, so automatic
  compaction cannot summarize or shrink that history.  This is intentional
  fail-closed behavior.  Ordinary chat works without a reset, but very long
  marked histories may still need manual maintenance.
- **Safe mode intentionally drops prior chat context**: a marked chat's online
  request contains trusted system/persona plus the current utterance, not earlier
  online turns.  The person can continue chatting normally, but the model will
  not remember those earlier turns while the durable marker remains.  The marker
  is never cleared automatically by this phase.
- **Bridge external history**: the local answer is a real sent WeChat message and
  remains in the bridge's own chat archive.  For a chat that has used the local
  path, the durable marker makes ordinary requests use only the current
  utterance; the bridge archive itself is not scrubbed or deleted.
- **Summary paraphrase**: a bridge history summary that paraphrases the excerpt
  and drops the fixed phrases is still excluded because a marked chat's request
  contains no prior window/history at all.  If the marker file is deleted and a
  later summary contains no fixed phrase, that is the remaining theoretical gap.
- **Group policy**: groups are fail-closed for this KB path and keep ordinary
  online chat.  Opening a read-only group path would require a separate
  authorization and privacy review.

## Rollback

Uninstall the managed row (above) and restart DSH.  The installer's backups are
`cordis.patch.yml.bak-wechat-kb-<timestamp>`.  The plugin is additive: it has no
installed WeChatAgent file change.  The server adds the stateless
`/api/integration/kb-intent` classifier endpoint and the
`t_integration_image_task` table.  For a new database apply
`server/sql/migrations/20261210_t27_image_task_up.sql`; if the T27 table already
exists, apply `server/sql/migrations/20261211_t28_image_delivery_up.sql` for the
T28 link columns/indexes, then
`server/sql/migrations/20261212_t29_native_image_up.sql` for the T29 picture
columns/index.  A fresh `server/sql/init.sql` already includes all three.
Rollback: stop the image worker, apply the T29 `_down.sql`, then the T28
`_down.sql` if it was applied, then the T27 `_down.sql` to drop the table.  The
local-history marker contains
only SHA-256-derived chat keys; after uninstalling you may delete
`runtime/wechat-kb/local-chats.json` if you want to reset the history-injection
guard.

## Tests

`tests/policy.test.mjs` covers explicit lookup/personal fast paths (including
project-experience summary variants such as `总结我的项目经验`), question-shaped
preference confirmation, evidence/TOC rejection, section-grouped bounded rendering,
list/sentence-boundary clipping, conditional truncation notice, trusted
`SOCIAL_VOICE_NOTICE` tail detection, source neutralization and both
authorization gates.  `tests/preferences.test.mjs` covers the explicit
name/language/reply-format command parser, unsupported-field refusal and local
renderers.  `tests/state.test.mjs` covers the read-only whitelist/session mapping,
account namespace and ambiguity.  `tests/kb-client.test.mjs` covers the
loopback-only HTTP contract, classifier request/status validation, token
handling, error mapping and response bounds.  `tests/policy.test.mjs` includes
the live-shaped bridge wrapper (`<untrusted_chat>`, speaker prefix, voice
annotation, hint) and verifies extraction/rendering boundaries.
`tests/prefix-commands.test.mjs` covers Chinese/ASCII colons, spoken commas,
ASR whitespace, save/view/forget fields, empty/invalid local usage and ordinary
text that must not become a command; it also covers `生图` colon/comma prompts,
the whitespace rejection, `生图`/`图生图` prompt bounds and `生图结果` task-id validation.
`tests/plugin.test.mjs` covers
prefix lookup through real wrappers/ASR variants, ordinary text with no prefix
skipping classifier/KB/memory, ordinary safe reconstruction after a marked local
turn, recognized-prefix failure/no-evidence local closure, empty/invalid usage,
group/unapproved upstream pass-through (including prefix-shaped text),
missing-token behavior, turn/end scrubbing, user-only scrub for failed turns,
unsupported-scrub safe normal-chat reconstruction with compaction still guarded,
post-restart reconstruction from wrapper/archive history, recursive safe-request
pass-through, host-offered `RESPOND_VOICE` preservation, prefix preference
save/view/forget across restart, missing identity/permission/unsupported-field
fail-closed paths, prefix-after-KB voice/ordinary continuity, marked-chat current
image/image-only safe reconstruction with old-image/history exclusion, format-repair
turns carrying a current image using a fixed safe repair prompt, image-model output
normalization (missing RESPOND / empty OCR gets a meaningful local no-text reply),
text image commands (including an image-attached command) bypassing the history
guard, auxiliary image turns staying on the auxiliary notice,
repair/seed safe notices plus guard-prompt scrubbing, the
local-reply phrase tripwire, auxiliary-call excerpt exclusion, full
shadowed-node `sourceEventSeqs`, and media bypass.  Image tests cover the queued
local acknowledgement (automatic and manual wording), stable batch-id/prompt
dedupe key, chat-scope/account delivery snapshot, group/ordinary pass-through,
`生图结果` URL rendering, processing/failure states, missing permission/token,
malformed task ids, non-official URL refusal, and that neither the prompt nor the
result URL enters a later safe reconstruction.
`tests/kb-client.test.mjs` also covers the image create/status methods, the
required 64-hex chat scope, optional recipient/account fields, delivery-state
validation, and exact official HTTPS result URL validation.
`tests/install.test.mjs` covers idempotent install, dry-run, verify, uninstall,
backups and the installed-program guard.  The server-side
`server/tests/test_t26_kb_intent.py` covers loaded/local-timeout/invalid/unavailable
providers, ordinary-vs-private online gating, exact JSON output, `kb:intent`
scope, extra-field rejection, and a `search + kb:intent` credential that can
classify but cannot call `/ask`.  `server/tests/test_t27_image_generation.py`
(22 tests) covers the dedicated `image` permission, fixed model/size/resolution/n/
quality body, stable-key dedupe and single paid creation, official `.com`→`.ai`
result host rewrite, exact HTTPS allowlist, no-redirect handling, bounded polling,
deadline, restart-safe status, create-timeout `uncertain`, backend-key fail
closed, private delivery snapshot acceptance, image-to-image reference resolution
only from the same credential/account/authorized private chat, `image_urls` passed
without client URL/upload, cross-chat/account/foreign/non-completed/missing/invalid
reference denial, single paid create for a retried image-to-image key, and that
prompts/unsafe URLs are not returned.  `server/tests/test_t28_image_delivery.py`
(33 tests) covers the
loopback native hook seam, live-shaped `readerAccountId`/`databaseAccounts`
basename binding (including account-switch and reader-directory mismatch
rejection), whitelist/work-mode/`image`-permission revalidation, group/revoked/
mapping skip behavior, `pending→checking→sending` at-most-once link state, reader
messages exact text + non-zero `serverId` `confirmed`, native picture `SendImgMsg`
payload/path/header, bounded official download and PNG-in-`outgoing-images`,
type-3/MD5/serverId picture confirmation, definitive download/PNG/HTTP/`ret!=0`
link fallback, ambiguous picture no-link/no-resend, restart `sending` receipt-only,
`preparing` safe retry, timeout/5xx `unconfirmed`, manual status fallback, and
worker image-first/link-second delivery without duplicate provider or native calls.
All
HTTP, WeChat, DSH and model objects are synthetic; no real token, database,
Chroma, Ollama, DeepSeek, AICodeWith, DSH session or WeChat message is touched.
