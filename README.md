# DrouT — local intelligent API router

DrouT runs a private, localhost-only API gateway for your provider credentials and connected apps. The dashboard puts providers on the left, the live routing core in the middle, and app/agent access on the right. Existing SQLite data and provider credentials are preserved when you update the project files.

## Install or update on Windows

1. Close the old DrouT/router server window with **Ctrl+C**.
2. Extract these package files into your existing `local_api_router_mvp` folder and choose **Replace** for the included files. Keep your existing `.venv` and local data folder.
3. Double-click **`Start-DrouT.cmd`**. It creates a private Python environment if needed, installs the required packages, starts the service on `127.0.0.1:8317`, waits for it to answer, and opens the dashboard.
4. Double-click **`Stop-DrouT.cmd`** when you want to stop DrouT.

First run asks you to set a dashboard password of at least 12 characters. Existing installations keep their saved routes, app records, and login password. Your SQLite database and OS credential-store entries are kept in place.

The launcher needs Python 3.10+ available on Windows. On first launch, an internet connection is required to install packages from `requirements.txt`. If Windows asks for permission, DrouT only needs local loopback access. It binds to `127.0.0.1` and should not be exposed to a public network.

## Dashboard features

- **Live three-column view:** providers → DrouT Core → apps and agents, with request/response pulses driven by real traffic. The motion pauses when there is no activity; reduced-motion settings are respected.
- **Provider controls:** add, test, edit, pause/resume, remove, choose task category, set a monthly local token cap, and drag providers to adjust priority. The Test button contacts that provider and can consume quota.
- **App controls:** one card per client with its own DrouT API key, usage, first-connection time, category, Allow/Deny, Setup/Copy, and key rotation. App order also sets the relative priority of its waiting requests.
- **Task categories and routing:** assign provider and app categories such as General, Chat, Coding, Research, or Vision. Apps may use `drout/<category>` as the model name; DrouT selects an eligible provider in that category. Providers sharing a public alias form a prioritized fallback group.
- **Queue controls:** up to three requests may be processed at a time. Waiting requests appear on the right and can be dragged to change order. Dragging a provider changes provider routing priority. A request already being sent upstream cannot be reprioritized or withdrawn.
- **Failover and cooldowns:** DrouT tries the next eligible provider when an upstream fails. HTTP 429, 503, timeout, and gateway/network failures trigger short local cooldowns. Paused routes, missing keys, and local token caps are skipped.
- **Provider health:** the dashboard shows paused, ready, fallback, and cooldown states, latest test status, observed usage, and response time.
- **`/v1/models`:** an authenticated OpenAI-style model list includes provider aliases and `drout/<category>` aliases.
- **Live Test Simulator:** make a real, small request for a selected category from the dashboard without opening another client.
- **Activity history:** recent request outcome, selected provider/model, and locally observed token counts. Clear history from the dashboard.
- **Keyless backup/restore:** export and restore routing settings, categories, and app labels. Provider API keys are excluded. Restored app keys are newly generated and shown during restore; enter provider keys again using Edit.
- **Optional sound:** subtle, generated interface tones can be toggled on; sound is off by default.

## Connect an app or agent

1. Select **Add app** and create a dedicated key. Use the card’s **Setup** action to copy the base URL, key, and category model. Use **Rotate key** if an older key cannot be retrieved.
2. In the app’s OpenAI-compatible provider settings, enter:
   - **Base URL:** `http://127.0.0.1:8317/v1`
   - **API key:** that app’s `drout_...` key
   - **Model:** the shown category alias (for example `drout/coding`) or a provider alias configured on the left
3. The app must be on the same computer as DrouT. An app marked **Denied** or a revoked key receives an authorization error.

DrouT accepts `POST /v1/chat/completions` and authenticated `GET /v1/models`. Use OpenAI-compatible chat messages. The Gemini adapter currently supports text chat; tool/function calls, image/audio input, and multimodal conversion are not implemented.

### Streaming behavior

Requests with `stream: true` receive an OpenAI-compatible Server-Sent Events response, so clients that require SSE can connect. In this build DrouT buffers the upstream completion first, then emits the answer as SSE chunks; this is **SSE compatibility, not live token-by-token upstream streaming**. The Gemini Interactions adapter also uses a non-streaming upstream request.

## Add Google Gemini

1. Get an API key from Google AI Studio. Do not enter your Google account password.
2. Select **Add provider → Use Google Gemini preset**.
3. Confirm the base URL and protocol. The preset model is `gemini-3.5-flash-lite`, based on the model you reported as working. If AI Studio displays a different exact API model ID for your key/project, enter that ID in **Upstream model ID**.
4. Paste the API key, choose a category and alias, save, and press **Test**.

DrouT sends `POST /v1beta/interactions` with `x-goog-api-key`, `store: false`, and basic text conversion from OpenAI-style messages. Free-tier access and capacity are controlled by Google and depend on the model/project; DrouT cannot guarantee provider availability. The Test action sends a real generation request.

## Security and operations

- Provider API keys and app keys are kept in the operating-system credential store; the dashboard database stores app-key digests and non-secret settings. Backups never include credentials.
- Use a unique app key per app. Deny, rotate, or revoke keys when they are no longer needed.
- Keep the service bound to `127.0.0.1`; this prototype is not meant for public hosting or untrusted networks.
- Local token counts are observed from provider responses when available. They are not a provider quota balance, and concurrent usage may lag.
- Provider pause stops new route selection; a request already in progress may finish.
- The queue and cooldown schedule are in-memory and reset when DrouT restarts.
