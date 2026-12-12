# Kimi Code provider

This fork can use a Kimi Code membership API key instead of OrcaRouter. Kimi Code API requests consume the same membership quota as the official clients, including its rolling and monthly limits. Create the key in the Kimi Code Console; the Desktop login session itself is not a reusable API key.

Official provider documentation: [Kimi Code API access](https://www.kimi.com/code/docs/en/) and [membership limits](https://www.kimi.com/code/docs/en/kimi-code/membership.html).

## Configure during tracker import

For the overseas endpoint:

```bash
python -m aihawk.resume_integration import \
  --workspace /path/to/isolated-aihawk \
  --tracker /path/to/applications.csv \
  --answers /path/to/looking_for.md \
  --resume /path/to/resume.pdf \
  --kimi-model kimi-for-coding \
  --limit 5
```

Use `--kimi-model k3.1-pro` when that model is included in the membership. Add `--kimi-china` for the China endpoint. The option sets `base_url`, `key_env`, `key_url`, and all three model settings in `aihawk.yaml` without changing the tracker.

For the separate pay-as-you-go **Kimi Open Platform**, use `--kimi-open-platform --kimi-model kimi-k3.1-pro`. Its endpoint is `https://api.moonshot.ai/v1` (`https://api.moonshot.cn/v1` with `--kimi-china`). Open Platform keys and billing are separate from Kimi Code membership keys and quota; an Open Platform account must have an active balance.

To store the key under another environment variable, add `--kimi-key-env YOUR_VARIABLE_NAME` during import and set that same variable before starting AIHawk.

Set the key in the environment before starting AIHawk:

```bash
export KIMI_API_KEY='your-key-from-the-Kimi-Code-Console'
export AIHAWK_DISABLE_TELEMETRY=1
aihawk --workspace /path/to/isolated-aihawk
```

On PowerShell, use `$env:KIMI_API_KEY = 'your-key'` and `$env:AIHAWK_DISABLE_TELEMETRY = '1'`. Do not commit the key or workspace.

## What the adapter changes

- The OpenAI-compatible client uses the configured endpoint and model and identifies itself as AIHawk.
- Provider credentials are removed from the Firefox subprocess environment.
- Normal job scoring uses structured `/chat/completions` when the provider is not OrcaRouter instead of Orca's private `/systemone` endpoint.
- Orca-only balance, price-list, and charge-settlement calls are skipped. Token usage is still recorded when the provider returns it.
- Telemetry names the actual provider host; it can be disabled with `AIHAWK_DISABLE_TELEMETRY=1`.
- Key prompts and settings name the configured provider.

The adapter does not change AIHawk's browser-control protocol. Real provider support for image inputs and strict JSON-schema responses must pass the local model-driven sandbox before any employer form is attempted. Kimi's public documentation describes Kimi Code as a programming-focused benefit; it does not explicitly settle every non-coding standalone-agent use.
