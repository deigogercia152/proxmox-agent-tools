# LLM proxy (LiteLLM) and prompt caching

Every call to the model resends the tool schemas, the system prompt and the whole chat, tool results
included. One answer with several tool calls resends it several times. That input is most of the bill.

Anthropic's OpenAI-compatible endpoint (`https://api.anthropic.com/v1`) does **not** support prompt
caching ([docs](https://platform.claude.com/docs/en/api/openai-sdk)). The `litellm` service sits between
Open WebUI and Anthropic: Open WebUI keeps speaking the OpenAI format, LiteLLM calls the native Messages
API and marks two cache breakpoints on every request ([litellm/config.yaml](../litellm/config.yaml)):

| Breakpoint | Effect |
|------------|--------|
| System message | Tool schemas and system prompt are read from cache after the first call. |
| Last message | The next call of the same chat reads the whole previous history from cache. |

A cache read costs about 0.1x the input price; a cache write 1.25x. Entries live 5 minutes, refreshed on
every read, so a chat you keep answering stays cached; one you come back to after a pause pays a write again.

GPT connections stay direct: OpenAI caches automatically.

## Setup

```bash
cd /opt/infra-brain
cp config/litellm.env.example config/litellm.env   # ANTHROPIC_API_KEY, LITELLM_MASTER_KEY
chmod 600 config/litellm.env
docker compose --profile webui up -d
docker compose logs litellm | tail -n 20            # should end with the proxy listening on port 4000
```

`config/litellm.env` is required: `docker compose --profile webui up` fails without it, so the proxy never runs without
its key.

Then in Open WebUI (as admin):

1. Admin Settings → Connections → OpenAI API: add `http://litellm:4000/v1` with key `LITELLM_MASTER_KEY`.
2. Remove or disable the old `https://api.anthropic.com/v1` connection, so chats cannot bypass the cache.
3. Workspace → Models: if your model was based on the old connection's `claude-haiku-5-5`, select the
   new one as base model and check that both tool sets are still enabled.

## Verify the cache works

Anthropic Console → Usage: after a few turns of one chat, *cache read* tokens should be most of the input.
If they stay at zero, check `docker compose logs litellm` and that the chat uses the new connection.
Prompts shorter than the model's minimum (512 tokens on Haiku 5.5) are never cached; a chat with the
tools enabled is far above it.

## Roll back

Point Open WebUI back to `https://api.anthropic.com/v1` with the Anthropic key. Chats keep working,
without cache.

## Upgrade

The image is pinned (`LITELLM_TAG` in `.env` overrides it). Pick a release at least two weeks old from
[the releases page](https://github.com/BerriAI/litellm/releases) and test one chat before relying on it.
