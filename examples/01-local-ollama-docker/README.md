# Example 01 — Local Ollama + Docker + Web Chat

Run Sidekick **without Telegram or a hosted LLM**. Everything runs in Docker, the LLM runs on your machine via Ollama, and you chat with the bot in your browser at <http://localhost:8080/chat>.

This is the fastest way to kick the tires before deciding whether to wire up Telegram, Slack, or Anthropic.

---

## What you'll have when it's running

- A local Sidekick container, no Telegram bot needed
- A local Ollama container running `qwen2.5:14b` (decent tool-use on commodity hardware)
- A web UI at <http://localhost:8080> with **Chat, Dashboard, Reminders, Tasks, Calendar, Settings, System** pages

## Prerequisites

- Docker Desktop or Docker Engine + Compose **v2.20 or newer** (`docker compose version`)
- ~12GB free disk space (qwen2.5:14b is ~9GB plus image/data overhead)
- **GPU (recommended)** — 16GB VRAM fits qwen2.5:14b Q4 comfortably. CPU works but is slow (10–30s per turn).
- A **Chronary API key** (free tier at <https://console.chronary.ai>) — Chronary is the calendar backend; it's the one cloud dependency this example doesn't drop.

> **Why is Chronary still required?** Sidekick's calendar tools talk to Chronary. The bot will start without it, but the Calendar page will fail and the agent's calendar tools will return errors. Chat and tasks work fine. Reminders can be viewed and edited but don't fire in this example (see [Caveats](#caveats-specific-to-this-example)).

## 5-minute setup

```bash
# 1. From the repo root, drop in the example .env (overwrites the default).
cp examples/01-local-ollama-docker/.env.example .env

# 2. Generate a strong random token and paste it into SIDEKICK_WEB_AUTH_TOKEN.
#    The web UI is bound to 0.0.0.0 inside the container (so the host can
#    reach it via the published port) and the bot refuses to start a
#    non-loopback dashboard without one. The placeholder value (or anything
#    under 16 characters) is refused too — check `docker compose logs` for
#    "Refusing to start web dashboard" if http://localhost:8080 won't load.
#      *nix:    python -c "import secrets; print(secrets.token_urlsafe(32))"
#      Windows: -join ((48..57)+(97..122)+(65..90) | Get-Random -Count 48 | %{[char]$_})

# 3. Open .env and paste your Chronary API key into CHRONARY_API_KEY.
#    Leave the AGENT_ID and CALENDAR_ID alone for the moment — the next step prints them.

# 4. Give the container's user the data folder. On Linux, Docker creates
#    ./data/sidekick as root and the container runs as another user.
docker compose run --rm --user root --entrypoint chown sidekick -R app:app /home/app/.config/sidekick

# 5. Bootstrap Chronary. This creates an agent + calendar tied to your key
#    and prints the IDs to paste back into .env. --entrypoint is required:
#    the image's default entrypoint starts the bot instead.
docker compose run --rm --entrypoint sidekick-init sidekick
#   → copy the printed CHRONARY_AGENT_ID and CHRONARY_CALENDAR_ID into .env

# 6. Bring up the stack with the ollama profile.
docker compose --profile ollama up -d

# 7. Pull the model into the ollama volume (~9GB, one-time download).
docker compose --profile ollama exec ollama ollama pull qwen2.5:14b

# 8. Open http://localhost:8080 in your browser. You'll land on a sign-in
#    page: paste the SIDEKICK_WEB_AUTH_TOKEN value. The session lasts 7 days.
#    Chat:      http://localhost:8080/chat
#    Dashboard: http://localhost:8080/
#    Scripts and curl can send the token as a header instead:
#      curl -H "Authorization: Bearer $TOKEN" http://localhost:8080/api/system
```

Watch the logs as you click around:

```bash
docker compose logs -f sidekick
```

Stop everything (state persists in `./data/sidekick` and the `ollama_data` volume):

```bash
docker compose down
```

## Things to try in the chat

- *"add milk, eggs, and tortillas to groceries"* — exercises the tasks backend
- *"what's on my grocery list?"* — exercises read tools
- *"clear out the completed groceries"* — exercises mutation tools

Open the **Tasks** page in the dashboard while you do this and you'll see the same items live; the agent and the web UI share state through the same SQLite database.

## GPU passthrough (NVIDIA)

The base `docker-compose.yml` keeps GPU off so it works on machines without one. To use your GPU, layer `docker-compose.gpu.yml` on top:

```bash
docker compose -f docker-compose.yml -f docker-compose.gpu.yml \
               --profile ollama up -d
```

That's the only change — same model, same chat URL, same volumes. The override adds an NVIDIA `deploy.resources.reservations.devices` block to the `ollama` service.

**Prerequisites**

- NVIDIA driver installed on the host: `nvidia-smi` must work outside Docker.
- [nvidia-container-toolkit](https://docs.nvidia.com/datacenter/cloud-native/container-toolkit/latest/install-guide.html) installed and configured for your container runtime.
- **Docker Desktop on Windows**: enable the WSL2 backend, install the NVIDIA driver on **Windows**, not inside WSL.

**Verify the GPU is in use**

```bash
docker compose --profile ollama exec ollama nvidia-smi
```

You should see your GPU listed with memory in use once a chat turn has loaded the model. If `nvidia-smi` fails *inside* the container but works on the host, the container-toolkit step above didn't land.

**Pin VRAM budget per turn (optional)**

If the model is bigger than your VRAM, Ollama will spill some layers to CPU automatically. To tell it exactly how many layers to keep on GPU, open the dashboard's **Settings** page and set:

- **GPU layers (num_gpu)** — `999` to force every layer onto GPU, or a smaller number to leave headroom for other workloads. Leave blank for Ollama's auto-detect.
- **Context tokens (num_ctx)** — bigger context = more VRAM. Drop this if you're running close to the limit.

Changes apply immediately — no restart.

## Picking a different model

If 16GB VRAM is tight (or you don't have a GPU), pick a smaller model:

| Model | VRAM (Q4) | Notes |
|---|---|---|
| `qwen2.5:14b` (default) | ~9GB | Best tool-use we tested at ≤16GB. |
| `qwen2.5:7b` | ~5GB | Smaller, often a hair better at tool-calling than llama3.1:8b. |
| `llama3.1:8b` | ~5GB | Solid baseline. Project default for the non-example path. |

Pull it first: `docker compose --profile ollama exec ollama ollama pull <model>`. Then either change **Model** on the dashboard's **Settings** page (applies immediately, no restart) or edit `OLLAMA_MODEL` in `.env` and run `docker compose --profile ollama up -d` to recreate the container.

## Caveats specific to this example

- **Reminders won't fire.** The morning summary, pre-event alerts and custom reminders are delivered through Telegram. With no Telegram token, the scheduler still starts so the *Reminders* page works, but jobs that need to send a message are skipped, and the agent's reminder tools answer that the reminder system isn't available.
- **Local LLM tool-use is meaningfully worse than Claude.** Multi-step plans sometimes misfire. If something doesn't work, try again with a slight rephrasing — and consider swapping to Anthropic if you need production reliability.
- **The web UI binds to `0.0.0.0` inside the container** so the host browser can reach it. The host port (`8080`) is published only on localhost by default, so this is not internet-exposed. If you change Docker's port publishing, mind the security implications.
- **Example 01 requires an auth token.** The bot refuses to bind the dashboard to a non-loopback address (`0.0.0.0` inside the container) without `SIDEKICK_WEB_AUTH_TOKEN`, and it rejects the placeholder in `.env.example`, so step 2 is mandatory. Don't set `SIDEKICK_WEB_HOST=127.0.0.1` here: inside a container that is the container's own loopback, and the published port would reach nothing. (Outside Docker, a loopback bind makes the token optional.) Keep the token in place if you ever publish the port beyond localhost.
